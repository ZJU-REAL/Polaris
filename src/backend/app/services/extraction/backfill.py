"""按库补抽方法卡与研究缺口（Knowledge → 方法 / 研究缺口的空状态里那个按钮）。

结构化抽取（paper_extractions）只在「手动添加 → 后台补全」那条路上自动跑
（paper_enrich.enrich_paper）。研究任务 / 调研建起来的库走的是 wiki 编译那条路，
论文有全文却一张方法卡、一条缺口都没有；存量回填以前只有命令行
（app/cli/backfill_extractions.py）。

**不在调研路径里自动抽**：每篇每个 schema 一次长模型调用（方法 + 缺口 = 两次，
声明了学科的库再加一张学科卡），一次调研动辄几十篇，大多数人并不看方法 / 缺口页。
改成用户打开空页面时按需点一下，在后台跑、看得到进度。

- 只抽本库口径里的方法卡（内置 method 与学科包的 ``<包名>.method``）和缺口台账（gaps）。
- 只看库内的论文（scored / fetched / compiled / included）且有全文的。
- 幂等：已有产物的 schema 由 extract_paper 自己跳过；同一个库同时只跑一个回填，
  再点一次拿到的是正在跑的那个任务。
- 进度走 /paper-tasks/{task_id}/events：``extraction_progress``（done / total /
  extracted / failed）、最后 ``done``。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.library_direction import DirectionLibrary, LibraryPaper
from app.models.paper import Paper
from app.models.paper_extraction import PaperExtraction
from app.services.extraction.schemas import ExtractionSchema, schemas_for

logger = logging.getLogger(__name__)

GAPS_SCHEMA_ID = "gaps"
IN_LIBRARY_STATUSES = ("scored", "fetched", "compiled", "included")

#: 库 id → 正在跑的回填任务 id（单进程引擎；任务结束时移除）
_RUNNING: dict[uuid.UUID, str] = {}


def backfill_schemas(discipline: str | None) -> list[ExtractionSchema]:
    """方法 / 研究缺口两页要用的 schema（按库的学科口径）。"""
    from app.services.method_index import is_method_schema_id

    return [
        schema
        for schema in schemas_for(discipline)
        if is_method_schema_id(schema.id) or schema.id == GAPS_SCHEMA_ID
    ]


async def pending_papers(
    session: AsyncSession, library: DirectionLibrary
) -> tuple[list[uuid.UUID], int]:
    """(还缺方法卡或缺口台账、且有全文的库内论文 id, 有全文的库内论文总数)。"""
    schema_ids = {schema.id for schema in backfill_schemas(library.discipline)}
    paper_ids = list(
        (
            await session.execute(
                select(Paper.id)
                .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
                .where(
                    LibraryPaper.library_id == library.id,
                    LibraryPaper.status.in_(IN_LIBRARY_STATUSES),
                    Paper.full_text_path.is_not(None),
                    Paper.full_text_path != "",
                )
                .order_by(LibraryPaper.created_at, Paper.id)
            )
        )
        .scalars()
        .all()
    )
    if not paper_ids:
        return [], 0
    done: dict[uuid.UUID, set[str]] = {}
    rows = await session.execute(
        select(PaperExtraction.paper_id, PaperExtraction.schema_id).where(
            PaperExtraction.paper_id.in_(paper_ids),
            PaperExtraction.schema_id.in_(schema_ids),
        )
    )
    for paper_id, schema_id in rows.all():
        done.setdefault(paper_id, set()).add(schema_id)
    pending = [pid for pid in paper_ids if not schema_ids <= done.get(pid, set())]
    return pending, len(paper_ids)


def running_task(library_id: uuid.UUID) -> str | None:
    return _RUNNING.get(library_id)


async def _run(
    *,
    task_id: str,
    library_id: uuid.UUID,
    paper_ids: list[uuid.UUID],
    user_id: uuid.UUID,
    redis: Redis,
) -> None:
    from app.core.db import get_sessionmaker
    from app.core.events import EventBus, publish_paper_task_event
    from app.core.llm.router import get_llm_router
    from app.services.extraction.runtime import extract_paper
    from app.services.method_index import is_method_schema_id, refresh_paper_method_index

    bus = EventBus(redis)
    stats = {"total": len(paper_ids), "done": 0, "extracted": 0, "skipped": 0, "failed": 0}
    try:
        llm = get_llm_router()
        async with get_sessionmaker()() as session:
            library = await session.get(DirectionLibrary, library_id)
            if library is None:
                await publish_paper_task_event(
                    bus, task_id, "error", {"message": "LIBRARY_NOT_FOUND"}
                )
                return
            project_id = library.project_id
            schemas = backfill_schemas(library.discipline)
            await publish_paper_task_event(bus, task_id, "extraction_progress", dict(stats))
            for paper_id in paper_ids:
                paper = await session.get(Paper, paper_id)
                method_extracted = paper_extracted = paper_failed = False
                for schema in schemas if paper is not None else []:
                    try:
                        outcome = await extract_paper(
                            session,
                            paper,
                            schema_id=schema.id,
                            llm=llm,
                            user_id=user_id,
                            project_id=project_id,
                            library_id=library_id,
                        )
                        if outcome.status == "extracted":
                            await session.commit()
                            paper_extracted = True
                            method_extracted |= is_method_schema_id(schema.id)
                        elif outcome.reason not in ("already extracted", "no full text"):
                            paper_failed = True  # 模型输出读不出 / 抽空了：下次再点还会重试
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 — 一篇 / 一个 schema 失败不拖垮整批
                        logger.warning(
                            "extraction backfill failed for %s (%s)",
                            paper_id,
                            schema.id,
                            exc_info=True,
                        )
                        await session.rollback()
                        paper = await session.get(Paper, paper_id)
                        paper_failed = True
                if method_extracted and paper is not None:
                    try:
                        if await refresh_paper_method_index(
                            session,
                            paper,
                            user_id=user_id,
                            project_id=project_id,
                            library_id=library_id,
                        ):
                            await session.commit()
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 — 没有向量照样能列出来，只是搜不到
                        logger.warning(
                            "method index refresh failed for %s", paper_id, exc_info=True
                        )
                        await session.rollback()
                stats["done"] += 1
                if paper_failed:
                    stats["failed"] += 1
                elif paper_extracted:
                    stats["extracted"] += 1
                else:
                    stats["skipped"] += 1
                await publish_paper_task_event(bus, task_id, "extraction_progress", dict(stats))
        await publish_paper_task_event(bus, task_id, "done", dict(stats))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("extraction backfill task failed: %s", task_id)
        try:
            await publish_paper_task_event(
                bus, task_id, "error", {"message": f"{type(e).__name__}: {e}", **stats}
            )
        except Exception:  # noqa: BLE001
            logger.warning("failed to publish extraction backfill error", exc_info=True)


async def launch_backfill(
    session: AsyncSession,
    *,
    library: DirectionLibrary,
    user_id: uuid.UUID,
    redis: Redis,
) -> dict[str, Any]:
    """开始（或接上正在跑的）本库回填；返回 {task_id, total, already_running}。

    没有要抽的论文时 task_id 为 None、total 为 0——不起空任务。
    """
    from app.services import paper_enrich

    running = running_task(library.id)
    if running is not None:
        return {"task_id": running, "total": None, "already_running": True}
    paper_ids, _with_fulltext = await pending_papers(session, library)
    if not paper_ids:
        return {"task_id": None, "total": 0, "already_running": False}
    task_id = uuid.uuid4().hex
    try:
        await redis.setex(
            paper_enrich.paper_task_owner_key(task_id),
            paper_enrich._OWNER_TTL_SECONDS,
            str(user_id),
        )
    except Exception:  # noqa: BLE001
        logger.warning("extraction backfill owner registration failed; not launched")
        return {"task_id": None, "total": len(paper_ids), "already_running": False}
    library_id = library.id
    task = asyncio.create_task(
        _run(
            task_id=task_id,
            library_id=library_id,
            paper_ids=paper_ids,
            user_id=user_id,
            redis=redis,
        )
    )
    _RUNNING[library_id] = task_id
    # 与其它论文后台任务同一张表：测试收尾 / 引擎退出时一起取消、一起等
    paper_enrich._TASKS[task_id] = task

    def _done(_task: asyncio.Task) -> None:
        paper_enrich._TASKS.pop(task_id, None)
        if _RUNNING.get(library_id) == task_id:
            _RUNNING.pop(library_id, None)

    task.add_done_callback(_done)
    return {"task_id": task_id, "total": len(paper_ids), "already_running": False}
