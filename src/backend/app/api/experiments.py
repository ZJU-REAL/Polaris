"""Experiment Lab 路由（docs/task-system.md §7（原 api-m4.md §2/§4））。

权限：一律课题主人（非本人 404 不泄露存在性）；凭据校验属当前用户。
日志读取只走本地镜像文件（worker 轮询远端时同步写入），不在请求线程碰 SSH。
"""

import asyncio
import io
import posixpath
import time
import uuid
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import current_active_user
from app.api.chat_stream import sse_frame as _sse_frame
from app.core.db import get_session, get_sessionmaker
from app.core.events import EventBus, get_event_bus
from app.core.queue import TaskQueue, get_task_queue
from app.models.experiment import EXPERIMENT_TERMINAL_STATUSES, Experiment
from app.models.ssh_credential import SSHCredential
from app.models.user import User
from app.models.voyage import VoyageRun
from app.schemas.common import BatchResult, TrashBatchAction
from app.schemas.experiment import (
    ExperimentCreate,
    ExperimentDetail,
    ExperimentIntakeQuestion,
    ExperimentIntakeQuestions,
    ExperimentIntakeRequest,
    ExperimentLogsRead,
    ExperimentRead,
)
from app.services import experiments as experiments_service
from app.services import projects as projects_service
from app.services import ssh_exec

router = APIRouter(tags=["experiments"])

# 开题提问：按 idea 让 AI 提出它真正拿不准的开局问题（以环境设置为主，宁少勿凑，
# ≤5 个，带候选答案），代替静态表单字段；其余不确定点实验中经 ask 机制动态交互。
_INTAKE_MAX_QUESTIONS = 5
_INTAKE_SYSTEM_PROMPT = """\
你是 Experiment Lab 的开题助手。用户选定了一个研究想法，准备交给自动化实验 agent
（它会自己规划、写代码、建环境、跑实验、分析迭代）。请只提出**你自己拿不准、
而答案会影响开局**的问题——重点是环境与设置类的不确定性（比如模型/数据在服务器上的
位置、能用的 GPU 与显存、该用什么框架或镜像、评测怎么调用）。
只输出一个 JSON 对象，不要输出任何其他文字或 Markdown 代码块，格式：
{"questions": [{"question": "问题", "hint": "一句提示，帮助快速作答",
  "options": ["候选答案1", "候选答案2"]}]}
约束：
- **宁少勿凑**：真不确定的才问，1-3 个很正常，一个都没有就输出空列表；上限 5 个
- 不要按固定类别套模板（不是每个实验都要问数据集/基线/判据）；从这个想法的具体
  内容出发，找你规划或建环境时真正卡壳的点
- 每个问题要**明确、可直接作答**（问「Qwen3.5-4B 权重在服务器上的路径是什么」，
  不问「资源情况如何」这类空泛问题）
- 能从想法内容里读出答案的不要问；实验过程中能动态确认的细节不要问
- 每个问题尽量给 2-4 个**具体的候选答案**（options，用户可一键选择，也能自己填）；
  实在给不出合理候选就给空列表
- 用大白话，中文提问
"""


@router.post(
    "/projects/{project_id}/experiments/intake-questions",
    response_model=ExperimentIntakeQuestions,
)
async def experiment_intake_questions(
    project_id: uuid.UUID,
    data: ExperimentIntakeRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExperimentIntakeQuestions:
    """按 idea 生成开题问题（LLM 不可用/输出非法时降级为空列表，前端直接创建）。"""
    import json as _json

    from app.core.llm.base import Message
    from app.core.llm.router import get_llm_router
    from app.models.idea import Idea

    project = await projects_service.get_project(session, project_id=project_id, user_id=user.id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PROJECT_NOT_FOUND")
    idea = await session.get(Idea, data.idea_id)
    if idea is None or idea.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="IDEA_NOT_FOUND")

    user_prompt = (
        f"想法标题：{idea.title}\n"
        f"想法概述：{idea.summary or '（无）'}\n"
        f"想法详情：\n{(idea.content or '')[:4000]}"
    )
    try:
        result = await get_llm_router().complete(
            "experiment",
            [
                Message(role="system", content=_INTAKE_SYSTEM_PROMPT),
                Message(role="user", content=user_prompt),
            ],
            user_id=user.id,
            project_id=project.id,
        )
        start, end = result.content.find("{"), result.content.rfind("}")
        payload = _json.loads(result.content[start : end + 1])
        questions: list[ExperimentIntakeQuestion] = []
        for raw in payload.get("questions") or []:
            if not isinstance(raw, dict):
                continue
            question = str(raw.get("question") or "").strip()
            if not question:
                continue
            hint = str(raw.get("hint") or "").strip() or None
            options = [
                str(opt).strip()[:200]
                for opt in (raw.get("options") or [])
                if isinstance(opt, str) and str(opt).strip()
            ][:6]
            questions.append(
                ExperimentIntakeQuestion(question=question[:500], hint=hint, options=options)
            )
            if len(questions) >= _INTAKE_MAX_QUESTIONS:
                break
        return ExperimentIntakeQuestions(questions=questions)
    except Exception:  # noqa: BLE001 — 开题提问是增强项，失败不阻塞创建
        return ExperimentIntakeQuestions(questions=[])


_HEARTBEAT_SECONDS = 15.0
_STREAM_POLL_SECONDS = 1.0
_STREAM_INITIAL_TAIL = 200


async def _member_experiment(
    session: AsyncSession, experiment_id: uuid.UUID, user: User
) -> tuple[Experiment, str]:
    row = await experiments_service.get_experiment_for_user(
        session, experiment_id=experiment_id, user_id=user.id
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="EXPERIMENT_NOT_FOUND")
    return row


@router.post(
    "/projects/{project_id}/experiments",
    response_model=ExperimentRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_experiment(
    project_id: uuid.UUID,
    data: ExperimentCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    queue: TaskQueue = Depends(get_task_queue),
    bus: EventBus = Depends(get_event_bus),
) -> ExperimentRead:
    project = await projects_service.get_project(session, project_id=project_id, user_id=user.id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PROJECT_NOT_FOUND")
    try:
        experiment, voyage, idea_title = await experiments_service.create_experiment(
            session, project=project, data=data, user_id=user.id
        )
    except experiments_service.IdeaNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="IDEA_NOT_FOUND") from e
    except experiments_service.CredentialNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="CREDENTIAL_NOT_FOUND") from e
    except experiments_service.RunnerHostNotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="RESOURCE_NOT_FOUND") from e
    except experiments_service.RunnerHostUnavailableError as e:
        # 凭据被吊销/资源没绑凭据：请求本身合法但资源当前用不了 → 409
        raise HTTPException(status.HTTP_409_CONFLICT, detail="RESOURCE_UNAVAILABLE") from e
    await queue.enqueue("run_voyage", str(voyage.id))
    # 发起实验会顺带选中这个想法：通知想法页/列表刷新状态
    await bus.publish_notify(
        user.id, {"type": "idea.status", "idea_id": str(data.idea_id), "status": "promoted"}
    )
    return experiments_service.to_read(experiment, idea_title)


@router.get("/projects/{project_id}/experiments", response_model=list[ExperimentRead])
async def list_experiments(
    project_id: uuid.UUID,
    trashed: bool = False,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[ExperimentRead]:
    project = await projects_service.get_project(session, project_id=project_id, user_id=user.id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PROJECT_NOT_FOUND")
    rows = await experiments_service.list_experiments(
        session, project_ids=[project_id], trashed=trashed
    )
    return [experiments_service.to_read(exp, title) for exp, title in rows]


async def _manage_exp_project(session: AsyncSession, project_id: uuid.UUID, user: User):
    """取课题（回收站/删除用）；不存在 → 404。"""
    project = await projects_service.get_project(session, project_id=project_id, user_id=user.id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PROJECT_NOT_FOUND")
    return project


@router.delete("/experiments/{experiment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_experiment(
    experiment_id: uuid.UUID,
    permanent: bool = False,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> None:
    """默认移入回收站；permanent=true 永久删除（删本地目录，远端 workdir 不动）。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    await _manage_exp_project(session, experiment.project_id, user)
    if permanent:
        # 先移入回收站再清空（purge 只删已在回收站的），保证本地目录也被清理
        if experiment.trashed_at is None:
            await experiments_service.trash_experiments(
                session, project_id=experiment.project_id, ids=[experiment.id]
            )
        await experiments_service.purge_experiments(
            session, project_id=experiment.project_id, ids=[experiment.id]
        )
    else:
        await experiments_service.trash_experiments(
            session, project_id=experiment.project_id, ids=[experiment.id]
        )


@router.post("/experiments/{experiment_id}/restore", response_model=ExperimentRead)
async def restore_experiment(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExperimentRead:
    experiment, title = await _member_experiment(session, experiment_id, user)
    await _manage_exp_project(session, experiment.project_id, user)
    await experiments_service.restore_experiments(
        session, project_id=experiment.project_id, ids=[experiment.id]
    )
    await session.refresh(experiment)
    return experiments_service.to_read(experiment, title)


@router.post("/projects/{project_id}/experiments/batch", response_model=BatchResult)
async def batch_experiments(
    project_id: uuid.UUID,
    data: TrashBatchAction,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> BatchResult:
    await _manage_exp_project(session, project_id, user)
    if data.action == "trash":
        n = await experiments_service.trash_experiments(
            session, project_id=project_id, ids=data.ids
        )
    elif data.action == "restore":
        n = await experiments_service.restore_experiments(
            session, project_id=project_id, ids=data.ids
        )
    else:
        n = await experiments_service.purge_experiments(
            session, project_id=project_id, ids=data.ids
        )
    return BatchResult(affected=n)


@router.post("/projects/{project_id}/experiments/trash/empty", response_model=BatchResult)
async def empty_experiment_trash(
    project_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> BatchResult:
    await _manage_exp_project(session, project_id, user)
    n = await experiments_service.purge_experiments(session, project_id=project_id, ids=None)
    return BatchResult(affected=n)


@router.get("/experiments/{experiment_id}", response_model=ExperimentDetail)
async def get_experiment(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExperimentDetail:
    experiment, idea_title = await _member_experiment(session, experiment_id, user)
    base = experiments_service.to_read(experiment, idea_title)
    return ExperimentDetail(
        **base.model_dump(),
        plan=experiment.plan,
        runs=experiments_service.serialize_runs(experiment),
        report=experiment.report,
        metrics=experiment.metrics,
        figures=experiments_service.serialize_figures(experiment),
        iteration_state=experiment.iteration_state,
    )


@router.get("/experiments/{experiment_id}/figures/{index}/image")
async def get_experiment_figure_image(
    experiment_id: uuid.UUID,
    index: int,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> FileResponse:
    """实验图表 PNG（成员校验，模式同论文 figures 图片端点，docs/task-system.md §7）。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    figure = next((f for f in experiment.figures or [] if int(f.get("index", -1)) == index), None)
    path = Path(str(figure["path"])) if figure and figure.get("path") else None
    if figure is None or path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="FIGURE_NOT_FOUND")
    return FileResponse(
        path,
        media_type="image/png",
        filename=str(figure.get("name") or f"fig_{index}.png"),
        content_disposition_type="inline",
    )


# ---- 代码浏览：实验工作目录 = 项目的「代码仓库」，前端实时查看 ----

_CODE_FILE_MAX_BYTES = 200_000  # 单文件内容上限（超出截断，防大产物拖垮接口）


async def _open_exp_executor(session: AsyncSession, experiment: Experiment):
    """为 API 读操作打开实验的 SSH 执行器（凭据缺失/已删则抛 404）。"""
    if experiment.credential_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="CREDENTIAL_NOT_FOUND")
    credential = await session.get(SSHCredential, experiment.credential_id)
    if credential is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="CREDENTIAL_NOT_FOUND")
    return await ssh_exec.open_executor(
        credential=credential, exp_id=str(experiment.id), project_id=experiment.project_id
    )


async def _checkpoint_files(session: AsyncSession, experiment: Experiment) -> dict[str, str]:
    """voyage checkpoint 里的文件快照（服务器不可达时的回退来源）。

    exp_files（LLM 产出的源码）+ memory_md（实验记忆镜像，映射为 MEMORY.md）——
    记忆的真源在 checkpoint，断连时前端记忆页照常可读。
    """
    if experiment.voyage_id is None:
        return {}
    voyage = await session.get(VoyageRun, experiment.voyage_id)
    checkpoint = (voyage.checkpoint or {}) if voyage is not None else {}
    files = checkpoint.get("exp_files")
    out = {str(k): str(v) for k, v in files.items()} if isinstance(files, dict) else {}
    memory = checkpoint.get("memory_md")
    if memory:
        out["MEMORY.md"] = str(memory)
    return out


@router.get("/experiments/{experiment_id}/sysinfo")
async def experiment_sysinfo(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, Any]:
    """实验所在服务器的系统状态（CPU/内存/磁盘/GPU）——实验搭建/运行期间实时查看。

    课题主人可见（只读探测）；凭据缺失/已删 404；连不上 ok=false 而非 500。
    """
    experiment, _ = await _member_experiment(session, experiment_id, user)
    if experiment.credential_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="CREDENTIAL_NOT_FOUND")
    credential = await session.get(SSHCredential, experiment.credential_id)
    if credential is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="CREDENTIAL_NOT_FOUND")
    return await ssh_exec.probe_sysinfo(credential)


@router.get("/experiments/{experiment_id}/code")
async def list_experiment_code(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, Any]:
    """实验代码文件清单：优先 SSH 实时列 workdir；连不上回退 checkpoint 快照。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    try:
        executor = await _open_exp_executor(session, experiment)
        try:
            files = await executor.list_tree()
        finally:
            await executor.close()
        if files:
            return {"source": "ssh", "workdir": experiment.workdir, "files": files}
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 — 服务器不可达/超时 → 回退快照
        pass
    snapshot = await _checkpoint_files(session, experiment)
    return {
        "source": "checkpoint",
        "workdir": experiment.workdir,
        "files": [{"path": p, "size": len(c.encode("utf-8"))} for p, c in sorted(snapshot.items())],
    }


@router.get("/experiments/{experiment_id}/code/file")
async def read_experiment_code_file(
    experiment_id: uuid.UUID,
    path: str = Query(..., description="workdir 内相对路径"),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, Any]:
    """读实验代码文件内容（相对路径过白名单校验；优先 SSH 实时，回退 checkpoint）。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    try:
        rel = ssh_exec._validate_relpath(path)
    except ssh_exec.SSHExecError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="BAD_PATH") from e
    data: bytes | None = None
    source = "ssh"
    try:
        executor = await _open_exp_executor(session, experiment)
        try:
            data = await executor.read_file(rel)
        finally:
            await executor.close()
    except HTTPException:
        raise
    except FileNotFoundError:
        data = None
    except Exception:  # noqa: BLE001 — 连接失败 → 回退快照
        data = None
    if data is None:
        snapshot = await _checkpoint_files(session, experiment)
        if rel not in snapshot:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="FILE_NOT_FOUND")
        data = snapshot[rel].encode("utf-8")
        source = "checkpoint"
    truncated = len(data) > _CODE_FILE_MAX_BYTES
    data = data[:_CODE_FILE_MAX_BYTES]
    binary = b"\x00" in data
    return {
        "path": rel,
        "source": source,
        "binary": binary,
        "truncated": truncated,
        "size": len(data),
        "content": "" if binary else data.decode("utf-8", errors="replace"),
    }


_ARCHIVE_FILE_MAX_BYTES = 1_000_000  # 打包时单文件上限（大产物跳过）
_ARCHIVE_TOTAL_MAX_BYTES = 30_000_000  # 打包总量上限
_ARCHIVE_MAX_FILES = 200


async def _collect_code_files(session: AsyncSession, experiment: Experiment) -> dict[str, bytes]:
    """收集实验代码文件内容（优先 SSH 实时；失败回退 checkpoint 快照），供打包下载。"""
    files: dict[str, bytes] = {}
    try:
        executor = await _open_exp_executor(session, experiment)
        try:
            entries = await executor.list_tree()
            total = 0
            for entry in entries[:_ARCHIVE_MAX_FILES]:
                size = int(entry.get("size") or 0)
                if size > _ARCHIVE_FILE_MAX_BYTES:
                    continue  # 大产物（模型权重等）不入包
                try:
                    data = await executor.read_file(str(entry["path"]))
                except Exception:  # noqa: BLE001 — 单文件读失败跳过
                    continue
                total += len(data)
                if total > _ARCHIVE_TOTAL_MAX_BYTES:
                    break
                files[str(entry["path"])] = data
        finally:
            await executor.close()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 — 服务器不可达 → 回退快照
        pass
    if not files:
        snapshot = await _checkpoint_files(session, experiment)
        files = {p: c.encode("utf-8") for p, c in snapshot.items()}
    return files


@router.get("/experiments/{experiment_id}/code/archive")
async def download_experiment_code_archive(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> Response:
    """实验代码打包下载（zip；SSH 实时收集，不可达回退快照）。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    files = await _collect_code_files(session, experiment)
    if not files:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="NO_CODE_FILES")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, data in sorted(files.items()):
            zf.writestr(path, data)
    name = f"experiment-{str(experiment.id)[:8]}-code.zip"
    return Response(
        buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/experiments/{experiment_id}/code/file/download")
async def download_experiment_code_file(
    experiment_id: uuid.UUID,
    path: str = Query(..., description="workdir 内相对路径"),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> Response:
    """单个代码文件原样下载（含二进制；SSH 实时，回退快照）。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    try:
        rel = ssh_exec._validate_relpath(path)
    except ssh_exec.SSHExecError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="BAD_PATH") from e
    data: bytes | None = None
    try:
        executor = await _open_exp_executor(session, experiment)
        try:
            data = await executor.read_file(rel)
        finally:
            await executor.close()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 — 缺失/不可达 → 回退快照
        data = None
    if data is None:
        snapshot = await _checkpoint_files(session, experiment)
        if rel not in snapshot:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="FILE_NOT_FOUND")
        data = snapshot[rel].encode("utf-8")
    # 与 Starlette FileResponse 一致，避免将中文文件名直接写入 Latin-1 响应头。
    name = posixpath.basename(rel)
    encoded = quote(name, safe="")
    if encoded == name:
        disposition = f'attachment; filename="{name}"'
    else:
        disposition = f"attachment; filename*=UTF-8''{encoded}"
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": disposition},
    )


@router.post("/experiments/{experiment_id}/cancel", response_model=ExperimentRead)
async def cancel_experiment(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    bus: EventBus = Depends(get_event_bus),
) -> ExperimentRead:
    experiment, idea_title = await _member_experiment(session, experiment_id, user)
    try:
        experiment = await experiments_service.cancel_experiment(session, experiment)
    except experiments_service.ExperimentAlreadyFinishedError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="EXPERIMENT_ALREADY_FINISHED") from e
    await bus.publish_notify(
        user.id,
        {
            "type": "experiment.status",
            "experiment_id": str(experiment.id),
            "status": experiment.status,
        },
    )
    if experiment.voyage_id is not None:
        await bus.publish_notify(
            user.id,
            {
                "type": "voyage.status",
                "voyage_id": str(experiment.voyage_id),
                "status": "cancelled",
            },
        )
    return experiments_service.to_read(experiment, idea_title)


def _resolve_log_path(experiment: Experiment, run_id: uuid.UUID | None) -> str | None:
    if run_id is not None:
        run = next((r for r in experiment.runs if r.id == run_id), None)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="RUN_NOT_FOUND")
        return run.log_path
    run = experiments_service.latest_run(experiment)
    return run.log_path if run else None


@router.get("/experiments/{experiment_id}/logs", response_model=ExperimentLogsRead)
async def get_experiment_logs(
    experiment_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(default=None),
    tail: int = Query(default=500, ge=1, le=5000),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExperimentLogsRead:
    experiment, _ = await _member_experiment(session, experiment_id, user)
    log_path = _resolve_log_path(experiment, run_id)
    lines, truncated = experiments_service.read_local_log_tail(log_path, tail)
    return ExperimentLogsRead(lines=lines, truncated=truncated)


@router.get("/experiments/{experiment_id}/logs/stream")
async def stream_experiment_logs(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> StreamingResponse:
    """SSE：轮询本地日志镜像的追加内容转发；15s 心跳；实验终态且无新增后收流。"""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    exp_id = experiment.id

    async def _snapshot() -> tuple[str, str | None]:
        """当前实验状态 + 最新 run 的日志路径（每轮重查，运行中会产生新 run）。"""
        async with get_sessionmaker()() as s:
            row = await experiments_service.get_experiment_for_user(
                s, experiment_id=exp_id, user_id=user.id
            )
        if row is None:
            return "failed", None
        exp = row[0]
        run = experiments_service.latest_run(exp)
        return exp.status, run.log_path if run else None

    async def stream() -> AsyncIterator[str]:
        status_now, log_path = await _snapshot()
        yield _sse_frame("status", {"status": status_now})
        offset = 0
        if log_path:
            lines, _trunc = experiments_service.read_local_log_tail(log_path, _STREAM_INITIAL_TAIL)
            path = Path(log_path)
            offset = path.stat().st_size if path.is_file() else 0
            if lines:
                yield _sse_frame("log", {"lines": lines})
        last_ping = time.monotonic()
        try:
            while True:
                status_now, new_path = await _snapshot()
                if new_path != log_path:  # 新 run：从头跟踪新文件
                    log_path, offset = new_path, 0
                if log_path:
                    path = Path(log_path)
                    if path.is_file():
                        size = path.stat().st_size
                        if size > offset:
                            with path.open("r", encoding="utf-8", errors="replace") as f:
                                f.seek(offset)
                                chunk = f.read()
                            offset = size
                            yield _sse_frame("log", {"lines": chunk.splitlines()})
                if status_now in EXPERIMENT_TERMINAL_STATUSES:
                    yield _sse_frame("end", {"status": status_now})
                    return
                if time.monotonic() - last_ping >= _HEARTBEAT_SECONDS:
                    yield ": ping\n\n"
                    last_ping = time.monotonic()
                await asyncio.sleep(_STREAM_POLL_SECONDS)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/experiments/{experiment_id}/terminal-logs", response_model=ExperimentLogsRead)
async def get_experiment_terminal_logs(
    experiment_id: uuid.UUID,
    tail: int = Query(default=500, ge=1, le=5000),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExperimentLogsRead:
    experiment, _ = await _member_experiment(session, experiment_id, user)
    path = experiments_service.terminal_log_path(experiment.id)
    lines, truncated = experiments_service.read_local_log_tail(str(path), tail)
    return ExperimentLogsRead(lines=lines, truncated=truncated)


@router.get("/experiments/{experiment_id}/terminal-logs/stream")
async def stream_experiment_terminal_logs(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> StreamingResponse:
    """Stream raw managed-command stdout/stderr independently from run.log."""
    experiment, _ = await _member_experiment(session, experiment_id, user)
    exp_id = experiment.id
    path = experiments_service.terminal_log_path(exp_id)

    async def _status() -> str:
        async with get_sessionmaker()() as current_session:
            row = await experiments_service.get_experiment_for_user(
                current_session,
                experiment_id=exp_id,
                user_id=user.id,
            )
        return row[0].status if row is not None else "failed"

    async def stream() -> AsyncIterator[str]:
        status_now = await _status()
        yield _sse_frame("status", {"status": status_now})
        lines, _truncated = experiments_service.read_local_log_tail(str(path), _STREAM_INITIAL_TAIL)
        offset = path.stat().st_size if path.is_file() else 0
        if lines:
            yield _sse_frame("log", {"lines": lines})
        last_ping = time.monotonic()
        try:
            while True:
                status_now = await _status()
                if path.is_file():
                    size = path.stat().st_size
                    if size > offset:
                        with path.open("r", encoding="utf-8", errors="replace") as file:
                            file.seek(offset)
                            chunk = file.read()
                        offset = size
                        yield _sse_frame("log", {"lines": chunk.splitlines()})
                if status_now in EXPERIMENT_TERMINAL_STATUSES:
                    yield _sse_frame("end", {"status": status_now})
                    return
                if time.monotonic() - last_ping >= _HEARTBEAT_SECONDS:
                    yield ": ping\n\n"
                    last_ping = time.monotonic()
                await asyncio.sleep(_STREAM_POLL_SECONDS)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
