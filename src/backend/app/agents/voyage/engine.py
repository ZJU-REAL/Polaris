"""VoyageEngine：持久化状态机，驱动 Navigator/Helm/Sextant 三元组闭环。

任务循环（docs/task-system.md §7）：计划载体是**带状态位的扁平步骤清单**（真源在
voyage_steps 行，run.plan 只是派生快照），调度规则 = 按 rank 取第一个非终态节点。

    planning → executing → verifying ─┬→ (下一节点) executing
                                      ├→ 原地重试（执行类错误，attempt < max）
                                      ├→ replanning → executing（template/loop）
                                      ├→ paused_gate（审批后 resume）
                                      ├→ paused_ask（agent 死路转向用户提问，回答后 resume）
                                      ├→ paused_error（pipeline 失败；无人值守 run 的降级兜底）
                                      └→ done / failed（failed 只由人拍板：cancel/驳回/放弃）
要点：
- 失败分派按 run.mode（docs/task-system.md §7（原 voyage-loop.md §5.1））：
  执行类错误（observation.error）在节点 max_attempts 内带诊断原地重试；
  判断类失败（校验未过）不重试——pipeline 直接停（paused_error 等人工修复后
  断点重试），template/loop 走重规划；on_failure="fail" 步骤（smoke/run 这类
  盲目重跑烧算力的）与各类重规划死路一律转 paused_ask 向用户提问
  （无人值守 run 没人回答，降级保持旧 paused_error 语义）；
- 重规划不再删行：旧尾部节点标 obsolete 留痕，新节点按 rank 间隙追加（seq 只增不改）；
- 每次尝试完整归档进 step.attempts（SSE 事件不持久，审计留痕一律落库）；
- requires_gate 步骤执行前创建 Gate 并暂停（结束本次后台任务），approve 后
  由 resume_voyage 续跑；resume 会把 paused_error 的失败节点复位重试；
- cancel 协作式：每步开始前查 DB status，状态写入用条件 UPDATE 防覆盖 cancelled；
- 全程向 Redis ``voyage:{id}:events`` 发布 status/step/log 事件；
- 步骤与 Sextant 的 tokens 累加到 run.usage，超出 budget.max_tokens 则暂停。
"""

import asyncio
import copy
import logging
import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.voyage.actions import ActionContext
from app.agents.voyage.checks import run_deterministic_checks
from app.agents.voyage.errorsig import error_signature
from app.agents.voyage.failures import (
    DB_BUSY_DETAIL_CHARS,
    MESSAGES,
    clear_auto_retry,
    describe_failure,
    error_record,
    pause_notice_message,
    schedule_auto_retry,
)
from app.agents.voyage.helm import Helm
from app.agents.voyage.navigator import Navigator, NavigatorError, done_criteria_for_kind
from app.agents.voyage.plan_edit import SIGNAL_TABLES, PlanEditError
from app.agents.voyage.sextant import Sextant
from app.core.db import get_sessionmaker, is_busy_error
from app.core.events import EventBus
from app.core.llm.router import LLMRouter, get_llm_router
from app.core.texts import coded, error_message_i18n, say, step_label
from app.models.base import utcnow
from app.models.gate import Gate
from app.models.llm_config import LLMUsage
from app.models.voyage import (
    IN_FLIGHT_STATUSES,
    TERMINAL_STATUSES,
    VoyageRun,
    VoyageStep,
    mode_for_kind,
)
from app.services import interdisciplinary_workflows
from app.services import voyage_messages as messages_service
from app.services.ai_evidence_context import (
    attach_observation_evidence,
    ensure_voyage_evidence_snapshot,
)

logger = logging.getLogger(__name__)

MAX_REPLANS = 2
_RANK_GAP = 100.0

# 出了没人接住的异常时，哪些状态的任务要被停到 paused_error：在途的四个，加上
# paused_gate（审批通过后续跑的那一刻状态还没改回来）。paused_ask 在等人回答、
# paused_error 已经停好了、终态已经结束——这些都不动。
_PARKABLE_STATUSES = IN_FLIGHT_STATUSES | {"paused_gate"}
# 出错那一刻的状态 → 出错位置（给人看的说明用）
_SOURCE_BY_STATUS = {"planning": "planner", "replanning": "planner", "verifying": "verifier"}
_PARK_DB_ATTEMPTS = 3


async def park_run(
    sessionmaker: async_sessionmaker[AsyncSession],
    bus: EventBus | None,
    run_id: uuid.UUID,
    *,
    exc: BaseException | None = None,
    error: dict[str, Any] | None = None,
) -> bool:
    """把任务停到 ``paused_error``（见 :func:`_park_run_once`）；本地库正忙就退避再试。

    这一笔写不进去的后果是任务悬在「运行中」却没人驱动，所以值得多等几次。"""
    for attempt in range(4):
        try:
            return await _park_run_once(sessionmaker, bus, run_id, exc=exc, error=error)
        except OperationalError as busy:
            if not is_busy_error(busy) or attempt == 3:
                raise
            await asyncio.sleep(min(2.0, 0.25 * 2**attempt))
    return False


async def _park_run_once(
    sessionmaker: async_sessionmaker[AsyncSession],
    bus: EventBus | None,
    run_id: uuid.UUID,
    *,
    exc: BaseException | None = None,
    error: dict[str, Any] | None = None,
) -> bool:
    """把一条没人驱动得下去的任务停到 ``paused_error``，并存下原因。返回是否真的停了。

    用自己的会话：调用它的时候，驱动任务的那个会话多半已经坏了（异常就是从它里面
    冒出来的）。状态用条件 UPDATE 改，绝不覆盖用户刚点的取消或已经落定的终态。

    ``exc`` 与 ``error`` 二选一：前者由这里归类成记录，后者是调用方已经组好的记录
    （对账发现任务反复恢复仍无进展时用）。
    """
    async with sessionmaker() as session:
        run = await session.get(VoyageRun, run_id)
        if run is None or run.status not in _PARKABLE_STATUSES:
            return False
        previous = run.status
        if error is None:
            source = _SOURCE_BY_STATUS.get(previous, "driver")
            error = describe_failure(exc or RuntimeError("unknown failure"), source=source)
        checkpoint = dict(run.checkpoint or {})
        checkpoint["last_error"] = error
        checkpoint.pop("reclaim", None)
        schedule_auto_retry(checkpoint, error)
        result = await session.execute(
            update(VoyageRun)
            .where(VoyageRun.id == run_id, VoyageRun.status == previous)
            .values(status="paused_error", checkpoint=checkpoint)
        )
        if result.rowcount == 0:
            await session.rollback()
            return False
        # 停在半路的步骤标成失败：否则界面上是「任务已暂停」配一个还在转的步骤。
        # 续跑时 resume() 会把它复位重做。
        stmt = select(VoyageStep).where(VoyageStep.run_id == run_id, VoyageStep.status == "running")
        for row in (await session.execute(stmt)).scalars().all():
            row.status = "failed"
            row.finished_at = utcnow()
            row.verdict = _error_verdict(error)
        await session.commit()
        await session.refresh(run)
        created_by, cursor = run.created_by, run.cursor
        # 给人看的一句话（何时自动重试），原始报错只进 payload
        notice, notice_payload = pause_notice_message(error, checkpoint)
        serialized: dict[str, Any] | None = None
        try:
            message = await messages_service.append_message(
                session,
                run_id,
                role="agent",
                kind="info",
                text=notice,
                payload=notice_payload,
            )
            serialized = messages_service.serialize_message(message)
        except Exception:  # noqa: BLE001 — 播报是尽力而为，任务已经停好了
            logger.warning("could not post the pause message for voyage %s", run_id, exc_info=True)
    if bus is None:
        return True
    try:
        await bus.publish_voyage_event(
            run_id,
            "log",
            {"message": notice, "level": "error", "at": utcnow().isoformat()},
        )
        if serialized is not None:
            await bus.publish_voyage_event(run_id, "message", {"message": serialized})
        await bus.publish_voyage_event(
            run_id, "status", {"status": "paused_error", "cursor": cursor}
        )
        if created_by is not None:
            await bus.publish_notify(
                created_by,
                {"type": "voyage.status", "voyage_id": str(run_id), "status": "paused_error"},
            )
    except Exception:  # noqa: BLE001 — 事件只是加速界面刷新，轮询照样能看到新状态
        logger.warning("could not publish pause events for voyage %s", run_id, exc_info=True)
    return True


def _ask(code: str, **params: Any) -> dict[str, Any]:
    """提问的 ``question``（中文原文）+ ``i18n``，直接 ``**`` 进 :meth:`_raise_ask`。"""
    text, i18n = say(code, **params)
    return {"question": text, "i18n": i18n}


def _info(code: str, **params: Any) -> dict[str, Any]:
    """播报的 ``text``（中文原文）+ ``i18n``，直接 ``**`` 进 :meth:`_post_agent_message`。"""
    text, i18n = say(code, **params)
    return {"text": text, "i18n": i18n}


def _error_verdict(error: dict[str, Any]) -> dict[str, Any]:
    """任务停下时把停在半路的那一步判失败：理由是 last_error 的那句话（带 i18n）。"""
    reason = str(error.get("message") or "")
    verdict: dict[str, Any] = {"passed": False, "reason": reason}
    if (i18n := error_message_i18n(reason)) is not None:
        verdict["i18n"] = i18n
    return verdict


def _step_name(step: VoyageStep) -> dict[str, Any] | str:
    """句子里提到一步时用的参数：认得的动作给 code（按语言出名字），否则原标题。"""
    label = step_label(step.action, step.title)
    # 中文照旧用原标题（text），英文按 code 出名字
    return {**label, "text": step.title} if label is not None else step.title


def _replan_progress(checkpoint: dict[str, Any], diagnosis: str) -> tuple[int, str, bool]:
    """签名感知的重规划计数：错误签名变了 = 有进展 = 计数清零（同 #354 的零进展哲学）。

    计数只累积「同一签名连续未解决」的调整次数——一路在换新错误的 run 永远不会
    因 MAX_REPLANS 打断用户。没存过上次签名（旧 checkpoint / 空诊断）时不清零，
    维持原计数语义。返回 (生效计数, 本次签名, 是否同签名重复)。"""
    sig = error_signature(diagnosis)
    last_sig = str(checkpoint.get("replan_signature") or "")
    replans = int(checkpoint.get("replans", 0))
    repeated = bool(sig) and sig == last_sig
    if sig and last_sig and not repeated:
        replans = 0
    return replans, sig, repeated


_ZERO_PROGRESS_DIRECTIVE = (
    "\n【零进展警告】上一次计划调整后错误签名没有变化——上次的方案没起作用。"
    "必须换一个根本不同的思路（换动作、换方法、绕开该依赖），不要再微调同类修复。"
)

# ask 的候选选项（消息是数据，标签存 zh/en 两份，前端渲染处按语言取）。
# 自由文本回答始终允许；choice 只是给用户的快捷入口与引擎的确定性分支键。
_ASK_OPTIONS: dict[str, list[dict[str, Any]]] = {
    "fatal_step": [
        {"id": "retry", "zh": "重试这一步（可附指示）", "en": "Retry (with instructions)"},
        {"id": "replan", "zh": "换个方案（请说明思路）", "en": "Change approach (describe how)"},
        {"id": "abort", "zh": "放弃任务", "en": "Give up"},
    ],
    "continue_abort": [
        {"id": "continue", "zh": "继续（可附指示）", "en": "Continue (with instructions)"},
        {"id": "abort", "zh": "放弃任务", "en": "Give up"},
    ],
    "no_progress": [
        {"id": "continue", "zh": "给出指示继续", "en": "Continue with instructions"},
        {"id": "finish", "zh": "按当前结果收尾", "en": "Wrap up with current results"},
        {"id": "abort", "zh": "放弃任务", "en": "Give up"},
    ],
    "done_criteria": [
        {"id": "accept", "zh": "接受当前结果为完成", "en": "Accept as done"},
        {"id": "continue", "zh": "继续补做（请说明）", "en": "Keep going (describe what)"},
        {"id": "abort", "zh": "放弃任务", "en": "Give up"},
    ],
    "budget": [
        {"id": "add_budget", "zh": "追加预算", "en": "Add budget"},
        {"id": "abort", "zh": "放弃任务", "en": "Give up"},
    ],
}


class _ExternallyTerminated(Exception):
    """状态被外部置为终态（如用户 cancel），本次驱动直接退出。"""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


def _serialize_step(step: VoyageStep) -> dict[str, Any]:
    return {
        "id": str(step.id),
        "seq": step.seq,
        "rank": step.rank,
        "title": step.title,
        "action": step.action,
        "params": step.params,
        "acceptance": step.acceptance,
        "requires_gate": step.requires_gate,
        "provenance": step.provenance,
        "observation": step.observation,
        "verdict": step.verdict,
        "status": step.status,
        "attempt": step.attempt,
        "attempts": step.attempts,
        "tokens": step.tokens,
        "started_at": step.started_at.isoformat() if step.started_at else None,
        "finished_at": step.finished_at.isoformat() if step.finished_at else None,
    }


def _step_def_from_row(row: VoyageStep, plan: list[Any] | None) -> dict[str, Any]:
    """从节点行重建步骤定义；迁移前的存量行缺列时回退到 run.plan 快照。"""
    fallback: dict[str, Any] = {}
    if isinstance(plan, list) and row.seq < len(plan) and isinstance(plan[row.seq], dict):
        fallback = plan[row.seq]
    acc = row.acceptance if isinstance(row.acceptance, dict) else {}
    provenance = row.provenance if isinstance(row.provenance, dict) else {}
    return {
        "title": row.title,
        "action": row.action,
        "params": row.params or {},
        "acceptance": acc.get("text") if "text" in acc else fallback.get("acceptance"),
        "checks": acc.get("checks") if "checks" in acc else fallback.get("checks"),
        "requires_gate": (
            row.requires_gate if row.requires_gate is not None else fallback.get("requires_gate")
        ),
        "on_failure": provenance.get("on_failure", fallback.get("on_failure")),
        "wrapup": provenance.get("wrapup", fallback.get("wrapup")),
    }


def _is_wrapup(step_def: dict[str, Any]) -> bool:
    """收尾步骤：把已完成工作变成产出的廉价终步（summarize/report/终编译等）。

    预算耗尽时收尾步骤仍放行、其余未执行步骤作废（docs/task-system.md §7 降级收尾），
    避免昂贵工作已完成却卡在最后一步 paused_error 而白费。
    """
    return bool(step_def.get("wrapup"))


class VoyageEngine:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        event_bus: EventBus | None = None,
        llm_router: LLMRouter | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker or get_sessionmaker()
        self._bus = event_bus
        llm = llm_router or get_llm_router()
        # 注入事件总线：长文本 stage 的 LLM 调用自动流式广播 token 增量到任务终端
        llm.event_bus = event_bus
        self._llm = llm
        self.navigator = Navigator(llm)
        self.helm = Helm()
        self.sextant = Sextant(llm)

    # ---- 入口 ----

    async def run(self, run_id: uuid.UUID) -> None:
        """首次驱动：无 plan 则先规划，再进入执行循环。"""
        try:
            await self._drive(run_id)
        except Exception as e:  # noqa: BLE001 — 兜底：任何漏出来的异常都不能让任务悬着
            await self._park_escaped(run_id, e)

    async def resume(self, run_id: uuid.UUID, *, reset_attempts: bool = True) -> None:
        """闸门审批 / paused_error 重试 / worker 重启后从断点续跑。

        失败节点复位重试（docs/task-system.md §7（原 voyage-loop.md）：人工修复代码后从断点续跑，
        前功不作废）：attempt 清零（历史已归档进 attempts），状态回 pending。

        ``reset_attempts=False``：对账自动恢复时用——没人看过、没人修过，步骤的尝试次数
        照旧累计，否则一条反复死掉的任务每次恢复都拿到一份全新的重试额度。
        """
        try:
            async with self._sessionmaker() as session:
                run = await session.get(VoyageRun, run_id)
                if run is None or run.status in TERMINAL_STATUSES:
                    return
                stmt = (
                    select(VoyageStep)
                    .where(
                        VoyageStep.run_id == run_id, VoyageStep.status.in_(("failed", "running"))
                    )
                    .order_by(VoyageStep.rank, VoyageStep.seq)
                )
                for row in (await session.execute(stmt)).scalars().all():
                    row.status = "pending"
                    if reset_attempts:
                        row.attempt = 0
                # 上一次停下来的原因到此作废：这次要是再出错，会写一条新的
                if "last_error" in (run.checkpoint or {}):
                    checkpoint = dict(run.checkpoint or {})
                    checkpoint.pop("last_error", None)
                    run.checkpoint = checkpoint
                await session.commit()
            await self._drive(run_id)
        except Exception as e:  # noqa: BLE001 — 同 run()
            await self._park_escaped(run_id, e)

    async def _park_escaped(self, run_id: uuid.UUID, exc: Exception) -> None:
        """没人接住的异常（规划、校验的模型调用，引擎自己的数据库写入……）到这里为止。

        以前它们直接掀翻驱动任务：状态停在 planning / executing / verifying，没有报错、
        没有提问，界面上是一条永远「在跑」的任务，对账还会每半小时把它重新拉起来再死
        一次。现在一律停到 paused_error 并写明原因。

        停不下来（比如数据库正被占用，这本身就可能是出错的原因）就隔一会儿再试几次；
        还不行才把原异常抛回去，交给对账的次数上限兜底。
        """
        logger.error("voyage %s driver failed: %r", run_id, exc, exc_info=exc)
        for attempt in range(_PARK_DB_ATTEMPTS):
            try:
                await park_run(self._sessionmaker, self._bus, run_id, exc=exc)
                return
            except Exception:  # noqa: BLE001
                logger.warning("could not pause voyage %s after a failure", run_id, exc_info=True)
                if attempt + 1 < _PARK_DB_ATTEMPTS:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise exc

    # ---- 事件发布 ----

    async def _emit_voyage(self, run_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
        if self._bus is not None:
            await self._bus.publish_voyage_event(run_id, event, data)

    async def _emit_notify(self, user_id: uuid.UUID | None, message: dict[str, Any]) -> None:
        # #721：通知频道按用户组织（notify:user:{id}），库化任务（无起源课题）
        # 一样能送达发起人；user_id 为空只剩 cron 等无人值守场景，静默跳过。
        if user_id is not None and self._bus is not None:
            await self._bus.publish_notify(user_id, message)

    async def _emit_status(self, run: VoyageRun) -> None:
        await self._emit_voyage(run.id, "status", {"status": run.status, "cursor": run.cursor})
        await self._emit_notify(
            run.created_by,
            {"type": "voyage.status", "voyage_id": str(run.id), "status": run.status},
        )

    async def _emit_step(self, run: VoyageRun, step: VoyageStep) -> None:
        await self._emit_voyage(run.id, "step", {"step": _serialize_step(step)})

    async def _emit_log(
        self,
        run: VoyageRun,
        message: str,
        *,
        level: str = "info",
        step_id: uuid.UUID | str | None = None,
    ) -> None:
        """结构化日志事件（任务详情页 terminal 消费）。

        level: info | step（步骤开始）| success（通过/完成）| error（失败/暂停）|
        plan（计划调整）| budget（预算收尾）| gate（人工审批）——前端据此上色。
        step_id 关联到某步骤（可点/高亮）。旧订阅端只读 message，向后兼容。
        """
        data: dict[str, Any] = {"message": message, "level": level, "at": utcnow().isoformat()}
        if step_id is not None:
            data["step_id"] = str(step_id)
        await self._emit_voyage(run.id, "log", data)

    async def _post_agent_message(
        self,
        session: AsyncSession,
        run: VoyageRun,
        *,
        kind: str,
        text: str,
        payload: dict[str, Any] | None = None,
        status: str = "none",
        step_id: uuid.UUID | None = None,
        i18n: dict[str, Any] | None = None,
    ) -> None:
        """agent 侧消息落对话流 + SSE `message` 事件（尽力而为，不影响主流程）。

        ``i18n``：这句话的 code + 参数（core/texts.py），存进 payload，读的时候按语言渲染。
        """
        if i18n is not None:
            payload = {**(payload or {}), "i18n": i18n}
        try:
            message = await messages_service.append_message(
                session,
                run.id,
                role="agent",
                kind=kind,
                text=text,
                payload=payload,
                status=status,
                step_id=step_id,
            )
        except messages_service.MessageSeqConflictError:
            return
        await self._emit_voyage(
            run.id, "message", {"message": messages_service.serialize_message(message)}
        )

    # ---- 用户建议消费（docs/task-system.md：非阻塞反馈在下一个决策点注入）----

    async def _drain_user_messages(self, session: AsyncSession, run: VoyageRun) -> list[Any]:
        """取未消费的用户建议（不标记）。标记与效果必须同一事务提交：
        用 :func:`messages_service.mark_chat_consumed` 后由调用方 commit，
        resume 重放时要么建议已随效果生效、要么原样留在队列。"""
        return await messages_service.pending_chat_messages(session, run.id)

    # ---- 向用户提问（paused_ask）：agent 死路不再打死任务，转成等人回答 ----

    async def _raise_ask(
        self,
        session: AsyncSession,
        run: VoyageRun,
        *,
        ask_kind: str,
        question: str,
        context: dict[str, Any] | None = None,
        options: list[dict[str, Any]] | None = None,
        step: VoyageStep | None = None,
        fallback_status: str = "paused_error",
        i18n: dict[str, Any] | None = None,
    ) -> None:
        """插入一条 ask 消息并把任务转 paused_ask（与 paused_gate 同构：结束本次
        后台任务，回答后由 resume_voyage 续跑）。

        - 幂等：同 run 同 (ask_kind, step_id) 已有 open 提问则不重复插
          （防 reconcile 重放 executing 状态时重复建）；
        - 无人值守 run（created_by 为空，cron 发起）没人会来回答，降级为
          ``fallback_status``（保持旧的 paused_error 语义，交 reclaim 机制处理）。
        """
        if run.created_by is None:
            await self._emit_log(run, f"需要人工处理：{question}", level="error")
            if fallback_status == "paused_error":
                await self._pause_on_error(
                    session,
                    run,
                    error_record(
                        "NEEDS_USER",
                        transient=False,
                        source="driver",
                        detail=question,
                        step_id=step.id if step is not None else None,
                        step_title=step.title if step is not None else None,
                    ),
                )
            else:
                await self._set_status(session, run, fallback_status)
            return
        step_id = step.id if step is not None else None
        existing = await messages_service.find_open_ask(
            session, run.id, ask_kind=ask_kind, step_id=step_id
        )
        if existing is None:
            payload: dict[str, Any] = {"ask_kind": ask_kind}
            if i18n is not None:
                payload["i18n"] = i18n
            if context:
                payload["context"] = context
            if options:
                payload["options"] = options
            try:
                message = await messages_service.append_message(
                    session,
                    run.id,
                    role="agent",
                    kind="ask",
                    text=question,
                    payload=payload,
                    status="open",
                    step_id=step_id,
                )
            except messages_service.MessageSeqConflictError:
                message = None
            if message is not None:
                await self._emit_voyage(
                    run.id,
                    "ask.created",
                    {"message": messages_service.serialize_message(message)},
                )
                await self._emit_notify(
                    run.created_by,
                    {
                        "type": "voyage.ask",
                        "voyage_id": str(run.id),
                        "question": question[:200],
                    },
                )
        # 终端叙事镜像（level=gate：黄色提示，与人工审批同一视觉家族）
        await self._emit_log(run, f"AI 有问题需要你回答：{question}", level="gate")
        await self._set_status(session, run, "paused_ask")
        # 实验状态镜像：详情页/列表不用轮询 voyage 也能显示「等你回复」
        if run.kind == "experiment":
            from app.services import experiments as experiments_service

            experiment = await experiments_service.mark_waiting_by_voyage(session, run.id)
            if experiment is not None:
                await self._emit_notify(
                    run.created_by,
                    {
                        "type": "experiment.status",
                        "experiment_id": str(experiment.id),
                        "status": experiment.status,
                    },
                )

    async def _consume_answered_asks(self, session: AsyncSession, run: VoyageRun) -> bool:
        """把已回答的提问变成行为（_drive 开头调用）。返回 False 表示任务已停。

        - abort 类回答在 API 侧直接置 failed，不会走到这里；
        - 回答文本由 API 侧镜像成一条建议消息（kind=chat），随 PR1 的注入点在
          下一个决策点生效——这里只做确定性效果与状态推进；
        - 效果与 ask.status='consumed' 同一事务提交（resume 重放幂等）。
        """
        asks = await messages_service.answered_asks(session, run.id)
        if not asks:
            return True
        for ask in asks:
            payload = ask.payload if isinstance(ask.payload, dict) else {}
            ask_kind = str(payload.get("ask_kind") or "")
            answer = await messages_service.answer_of(session, ask)
            answer_payload = (answer.payload if answer else None) or {}
            choice = str(answer_payload.get("choice") or "")

            # 人给了新输入 = 新的自主额度：重规划计数清零
            checkpoint = dict(run.checkpoint or {})
            checkpoint["replans"] = 0
            run.checkpoint = checkpoint

            if ask_kind == "done_criteria" and choice == "accept":
                ask.status = "consumed"
                await session.commit()
                await self._emit_log(run, "你确认按当前结果完成，任务收束", level="success")
                await self._set_status(session, run, "done")
                return False

            if ask_kind == "planning_failed":
                run.plan = None  # 重新规划（用户指示经建议消息注入 _plan）
                ask.status = "consumed"
                await session.commit()
                continue

            if ask_kind == "fatal_step" and choice == "replan" and ask.step_id is not None:
                node = await session.get(VoyageStep, ask.step_id)
                if node is not None and node.status not in ("passed", "obsolete"):
                    # 回答文本已由 API 镜像成建议消息，_navigator_edit 内部会 drain
                    step_def = _step_def_from_row(node, run.plan)
                    ok = await self._navigator_edit(
                        session,
                        run,
                        node,
                        step_def,
                        ignore_limit=True,
                        consume_ask=ask,
                    )
                    if not ok:
                        return False
                    continue

            if ask_kind in ("no_progress", "done_criteria") and choice == "finish":
                ask.status = "consumed"
                await self._wrapup_remaining(session, run, reason="你选择按当前结果收尾")
                continue

            if ask_kind == "done_criteria":
                # 继续补做：按用户指示扩展计划（否则所有步骤已 passed，
                # 循环会直接再撞一次完成标准终检）；指示文本经镜像建议消息 drain
                if not await self._extend_plan_from_user(session, run, ask):
                    return False
                continue

            # 其余（retry / continue / budget 追加等）：确定性效果已在 API 侧完成，
            # 失败节点由 resume() 复位、指示由建议消息注入，这里只标记消费
            ask.status = "consumed"
            await session.commit()
        return True

    async def _extend_plan_from_user(
        self,
        session: AsyncSession,
        run: VoyageRun,
        consume_ask: Any,
    ) -> bool:
        """完成标准未达成、用户要求继续：按其指示让 Navigator 在计划尾部补步骤。

        用户指示 = 未消费的建议消息（含 API 镜像的回答文本）。
        编辑生效与 ask 消费同一事务；Navigator 失败/空编辑转新的提问。
        返回 False 表示任务已停（转 paused_ask）。
        """
        await self._set_status(session, run, "replanning")
        rows = await self._active_rows(session, run)
        guidance_msgs = await self._drain_user_messages(session, run)
        combined = messages_service.guidance_text(guidance_msgs)
        synthetic = {"title": "完成标准未达成", "action": "", "params": {}}
        try:
            edit = await self.navigator.on_result(
                run,
                synthetic,
                "完成标准未达成，用户要求继续补做",
                self._plan_state_summary(rows),
                user_guidance=combined or None,
            )
        except NavigatorError as e:
            await self._emit_log(run, f"计划扩展失败：{e}", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="replan_error",
                **_ask("ask.extend_failed"),
                context={"error": str(e)},
                options=_ASK_OPTIONS["continue_abort"],
            )
            return False
        # 全部步骤已完成的场景下，唯一合法的扩展是**追加到末尾**：LLM 常给
        # insert_after 指向已完成节点 / update 已完成节点，会撞上应用期不变量
        # 「插入位置必须在当前执行点之后」（线上实测把用户逼到只能放弃）。
        # 归一化：只保留 add_nodes 且一律追加；顺带剥掉 requires_gate——
        # 用户刚拍板「继续补做」，LLM 生成的节点还带闸门（甚至塞动作名当闸门
        # 种类）会让用户对着自己的决定连环审批（线上实测连弹两次）。
        appended_ops = []
        for op in edit.get("edits") or []:
            if op.get("op") == "add_nodes":
                nodes = [{**node, "requires_gate": None} for node in (op.get("nodes") or [])]
                appended_ops.append({**op, "insert_after": None, "nodes": nodes})
        edit = {**edit, "edits": appended_ops}
        if edit.get("finish") or not edit.get("edits"):
            consume_ask.status = "consumed"
            await self._wrapup_remaining(session, run, reason="AI 判断无需补做，按当前结果收尾")
            return True
        try:
            added = await self._apply_plan_edit(session, run, edit, anchor=None)
        except PlanEditError as e:
            await self._emit_log(run, f"计划编辑被拒绝：{e}", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="replan_error",
                **_ask("ask.extend_rejected"),
                context={"error": str(e)},
                options=_ASK_OPTIONS["continue_abort"],
            )
            return False
        run.plan_iteration = run.plan_iteration + 1
        self._record_plan_event(
            run,
            source="user",
            reason=str(edit.get("reason") or "") or "用户要求继续补做",
            added=added,
            obsoleted=0,
            trigger_step=None,
        )
        if guidance_msgs:
            messages_service.mark_chat_consumed(guidance_msgs)
        consume_ask.status = "consumed"
        await self._regen_plan_snapshot(session, run)
        await session.commit()
        await self._emit_log(run, f"已按你的指示扩展计划（新增 {added} 步）", level="plan")
        await self._set_status(session, run, "executing")
        return True

    async def _wrapup_remaining(
        self, session: AsyncSession, run: VoyageRun, *, reason: str
    ) -> None:
        """按用户指令收束：作废剩余非收尾步骤，放行收尾步骤（与预算降级收尾同构）。

        与触发它的 ask 消费同一事务提交（调用方已把 ask.status 置 consumed 未提交）。
        """
        rows = await self._active_rows(session, run)
        finishing = self._budget_finishing_steps(run, rows)
        dropped = [r for r in rows if r.status not in ("passed", "obsolete") and r not in finishing]
        for r in dropped:
            r.status = "obsolete"
        if dropped:
            run.plan_iteration = run.plan_iteration + 1
            self._record_plan_event(
                run,
                source="user",
                reason=reason,
                added=0,
                obsoleted=len(dropped),
                trigger_step=None,
            )
            await self._regen_plan_snapshot(session, run)
        await session.commit()
        await self._emit_log(run, f"{reason}：作废 {len(dropped)} 个未执行步骤", level="plan")

    # ---- 状态持久化 ----

    async def _current_db_status(self, session: AsyncSession, run_id: uuid.UUID) -> str:
        stmt = select(VoyageRun.status).where(VoyageRun.id == run_id)
        return (await session.execute(stmt)).scalar_one()

    async def _set_status(self, session: AsyncSession, run: VoyageRun, status: str) -> None:
        """条件 UPDATE：绝不覆盖外部写入的 cancelled（协作式取消）。"""
        stmt = (
            update(VoyageRun)
            .where(VoyageRun.id == run.id, VoyageRun.status != "cancelled")
            .values(status=status)
        )
        result = await session.execute(stmt)
        await session.commit()
        if result.rowcount == 0:
            run.status = await self._current_db_status(session, run.id)
            raise _ExternallyTerminated(run.status)
        run.status = status
        if status in TERMINAL_STATUSES:
            # 资源租约兜底释放（R2 #677）：不管以哪种终态落定都不再占资源。
            # 正常路径由 runner cleanup 显式释放，这里是最后防线（幂等，无租约 no-op）
            from app.services import resource_leases as resource_leases_service

            await resource_leases_service.release_for_run(session, run.id)
        if status == "done":
            # 终态联动：仍非终态的关联实验随 voyage 落定为 done（报告动作完全不写
            # 终态，用户「接受当前结果」等路径都汇到这里；无关联实验时是 noop）
            from app.services import experiments as experiments_service

            experiment = await experiments_service.complete_by_voyage(session, run.id)
            if experiment is not None:
                # WS 状态联动：原先由报告动作的 _set_status 发，现在终态在这里落定
                await self._emit_notify(
                    run.created_by,
                    {
                        "type": "experiment.status",
                        "experiment_id": str(experiment.id),
                        "status": "done",
                    },
                )
        await self._emit_status(run)

    # ---- 主流程 ----

    async def _drive(self, run_id: uuid.UUID) -> None:
        async with self._sessionmaker() as session:
            run = await session.get(VoyageRun, run_id)
            if run is None or run.status in TERMINAL_STATUSES:
                return
            try:
                # mode 由 kind 静态决定（docs/task-system.md §7）；首次驱动时对齐，
                # 顺带覆盖迁移前创建的存量 run
                expected_mode = mode_for_kind(run.kind)
                if run.mode != expected_mode:
                    run.mode = expected_mode
                    await session.commit()
                await self._ensure_guidance_snapshot(session, run)
                # 已回答的提问先变成行为（可能重置计划 / 扩展计划 / 直接收束）
                if not await self._consume_answered_asks(session, run):
                    return
                if run.plan is None:
                    await self._plan(session, run)
                await self._ensure_step_rows(session, run)
                if run.status == "planning":
                    await self._set_status(session, run, "executing")
                await self._loop(session, run)
            except _ExternallyTerminated:
                # 外部 cancel：补发一次终态事件后安静退出
                await self._emit_status(run)

    async def _ensure_guidance_snapshot(self, session: AsyncSession, run: VoyageRun) -> None:
        """首次驱动时把本课题的跨学科工作流指引快照进 checkpoint["guidance"]。

        此后本次 run 只读快照：中途改配置不影响进行中任务，断点恢复无需再查表，
        且事后可回放「本次任务按哪一版指引跑的」。

        用户技能功能移除后（插件覆盖了那块能力），这份快照只剩跨学科工作流一个
        生产者；键名从 "skills" 改成 "guidance"，读取侧同时认旧键，进行中的任务
        不会在中途丢掉指引。
        """
        if "guidance" in (run.checkpoint or {}) or "skills" in (run.checkpoint or {}):
            return
        checkpoint = dict(run.checkpoint or {})
        snapshot: dict[str, list[dict[str, Any]]] = {}
        interdisciplinary = await interdisciplinary_workflows.snapshot_for_project(
            session, run.project_id
        )
        if interdisciplinary is not None:
            interdisciplinary_workflows.apply_to_guidance(snapshot, interdisciplinary)
            checkpoint["interdisciplinary_context"] = interdisciplinary
        checkpoint["guidance"] = snapshot
        run.checkpoint = checkpoint
        await session.commit()

    async def _plan(self, session: AsyncSession, run: VoyageRun) -> None:
        await self._set_status(session, run, "planning")
        context = (run.checkpoint or {}).get("params")
        context = dict(context) if isinstance(context, dict) else None
        # 用户建议注入规划（重规划场景：回答提问后 plan 被清空重来）
        guidance_msgs = await self._drain_user_messages(session, run)
        if guidance_msgs:
            context = context or {}
            context["user_guidance"] = messages_service.guidance_text(guidance_msgs)
        try:
            steps = await self.navigator.plan(run, context)
        except NavigatorError as e:
            run.plan = []
            await session.commit()
            await self._emit_log(run, f"规划失败：{e}", level="error")
            # 有人值守：转提问等指示；无人值守（cron）保持旧行为直接 failed
            await self._raise_ask(
                session,
                run,
                ask_kind="planning_failed",
                **_ask("ask.planning_failed"),
                context={"error": str(e)},
                options=_ASK_OPTIONS["continue_abort"],
                fallback_status="failed",
            )
            raise _ExternallyTerminated(run.status) from e
        run.plan = steps
        if run.done_criteria is None:
            run.done_criteria = done_criteria_for_kind(run.kind)
        if guidance_msgs:
            messages_service.mark_chat_consumed(guidance_msgs)
        await session.commit()
        await self._emit_log(run, f"计划就绪，共 {len(steps)} 步", level="success")

    async def _ensure_step_rows(self, session: AsyncSession, run: VoyageRun) -> None:
        """为 plan 中尚无记录的步骤补建节点行（首次规划/断点恢复）。"""
        stmt = select(VoyageStep.seq).where(VoyageStep.run_id == run.id)
        existing = {seq for (seq,) in (await session.execute(stmt)).all()}
        for seq, step_def in enumerate(run.plan or []):
            if seq in existing:
                continue
            session.add(self._new_step_row(run, seq=seq, rank=seq * _RANK_GAP, step_def=step_def))
        await session.commit()

    def _new_step_row(
        self, run: VoyageRun, *, seq: int, rank: float, step_def: dict[str, Any]
    ) -> VoyageStep:
        provenance: dict[str, Any] = {"plan_iteration": run.plan_iteration}
        if step_def.get("on_failure"):
            provenance["on_failure"] = step_def["on_failure"]
        if step_def.get("wrapup"):
            provenance["wrapup"] = True
        return VoyageStep(
            run_id=run.id,
            seq=seq,
            rank=rank,
            title=str(step_def.get("title", f"step {seq}")),
            action=str(step_def.get("action", "")),
            params=step_def.get("params") or {},
            acceptance={
                "text": step_def.get("acceptance"),
                "checks": step_def.get("checks"),
            },
            requires_gate=step_def.get("requires_gate") or None,
            budget=step_def.get("budget") or None,
            provenance=provenance,
            status="pending",
        )

    async def _active_rows(self, session: AsyncSession, run: VoyageRun) -> list[VoyageStep]:
        """非 obsolete 节点，按清单序（rank, seq）。"""
        stmt = (
            select(VoyageStep)
            .where(VoyageStep.run_id == run.id, VoyageStep.status != "obsolete")
            .order_by(VoyageStep.rank, VoyageStep.seq)
        )
        return list((await session.execute(stmt)).scalars().all())

    def _max_attempts(self, run: VoyageRun, row: VoyageStep) -> int:
        budget = row.budget if isinstance(row.budget, dict) else {}
        declared = budget.get("max_attempts")
        if declared:
            return int(declared)
        # pipeline 默认不隐式重试（副作用步骤需显式声明），template/loop 默认重试 1 次
        return 1 if run.mode == "pipeline" else 2

    async def _loop(self, session: AsyncSession, run: VoyageRun) -> None:
        while True:
            # 协作式取消：每步开始前查 DB status
            if await self._current_db_status(session, run.id) == "cancelled":
                run.status = "cancelled"
                await self._emit_status(run)
                return

            rows = await self._active_rows(session, run)
            node_index, node = next(
                ((i, r) for i, r in enumerate(rows) if r.status != "passed"),
                (len(rows), None),
            )
            if run.cursor != node_index:
                run.cursor = node_index
                await session.commit()
            if node is None:
                await self._finalize(session, run)
                return

            step_def = _step_def_from_row(node, run.plan)

            # 预算耗尽：降级收尾（docs/task-system.md §7）——收尾步骤放行把已完成
            # 工作变成产出，其余未执行步骤作废；确实无产出可收才 paused_error
            if self._budget_exceeded(run):
                finishing = self._budget_finishing_steps(run, rows)
                if node in finishing:
                    await self._emit_log(run, "预算已用尽，用已完成的结果收尾", level="budget")
                elif finishing:
                    dropped = [
                        r
                        for r in rows
                        if r.status not in ("passed", "obsolete") and r not in finishing
                    ]
                    for r in dropped:
                        r.status = "obsolete"
                    run.plan_iteration = run.plan_iteration + 1
                    self._record_plan_event(
                        run,
                        source="budget",
                        reason="预算用尽，跳过剩余步骤，用已完成的结果收尾",
                        added=0,
                        obsoleted=len(dropped),
                        trigger_step=None,
                    )
                    await self._regen_plan_snapshot(session, run)
                    await session.commit()
                    await self._emit_log(
                        run,
                        f"预算用尽，作废 {len(dropped)} 个未执行步骤，用已完成的结果收尾",
                        level="budget",
                    )
                    continue
                else:
                    await self._emit_log(run, "预算超限，尚无产出可收尾", level="error")
                    usage = run.usage or {}
                    await self._raise_ask(
                        session,
                        run,
                        ask_kind="budget",
                        **_ask("ask.budget"),
                        context={
                            "used_tokens": int(usage.get("total_tokens", 0)),
                            "max_tokens": int((run.budget or {}).get("max_tokens", 0) or 0),
                        },
                        options=_ASK_OPTIONS["budget"],
                    )
                    return

            # 复位失败节点（直接 run() 再驱动而未经 resume 复位时）
            if node.status == "failed":
                if not await self._handle_failure(session, run, node, node_index, step_def):
                    return
                continue

            # 人在环闸门
            if step_def.get("requires_gate") and not await self._gate_cleared(
                session, run, node, node_index, step_def
            ):
                return

            if not await self._execute_and_verify(session, run, step_def, node):
                return  # 动作主动向用户提问，任务已暂停

            if node.verdict and node.verdict.get("passed"):
                # 节点可携带 plan_signal（如 experiment.analyze 的继续/收束判定）：
                # 走 kind 确定性分支表做计划编辑，不经 LLM（docs/task-system.md §7）
                await self._apply_signal_edits(session, run, node)
                await self._set_status(session, run, "executing")
                continue
            if not await self._handle_failure(session, run, node, node_index, step_def):
                return

    async def _finalize(self, session: AsyncSession, run: VoyageRun) -> None:
        """所有节点走完 → voyage 级完成标准终检（docs/task-system.md §7）。"""
        criteria = run.done_criteria if isinstance(run.done_criteria, dict) else None
        checks = criteria.get("checks") if criteria else None
        if checks:
            verdict, _rubrics = run_deterministic_checks(
                checks, observation=None, checkpoint=run.checkpoint
            )
            if verdict is not None and not verdict.get("passed"):
                await self._emit_log(run, f"完成标准未达成：{verdict.get('reason')}", level="error")
                # 防"过早宣告完成"：转提问让用户裁决（接受为完成 / 指示补做 / 放弃）
                await self._raise_ask(
                    session,
                    run,
                    ask_kind="done_criteria",
                    **_ask("ask.done_criteria", reason=str(verdict.get("reason") or "")),
                    context={"reason": str(verdict.get("reason") or "")},
                    options=_ASK_OPTIONS["done_criteria"],
                )
                return
        await self._set_status(session, run, "done")

    # ---- 闸门 ----

    async def _gate_cleared(
        self,
        session: AsyncSession,
        run: VoyageRun,
        node: VoyageStep,
        node_index: int,
        step_def: dict[str, Any],
    ) -> bool:
        """闸门已批准返回 True；否则（创建/等待/驳回）处理状态并返回 False。"""
        checkpoint = dict(run.checkpoint or {})
        gates: dict[str, Any] = dict(checkpoint.get("gates") or {})
        # 键 = 节点 id；旧数据（迁移前 in-flight run）按游标键控，做读取回退
        entry = gates.get(str(node.id)) or gates.get(str(node_index))

        if entry:
            gate = await session.get(Gate, uuid.UUID(entry["gate_id"]))
            if gate is not None and gate.status == "approved":
                await self._set_status(session, run, "executing")
                return True
            if gate is not None and gate.status == "rejected":
                await self._emit_log(run, f"审批被驳回：{gate.comment or ''}", level="error")
                await self._set_status(session, run, "failed")
                return False
            # 仍在等待审批
            await self._set_status(session, run, "paused_gate")
            return False

        payload: dict[str, Any] = {
            "voyage_id": str(run.id),
            "step_seq": node_index,
            "step_title": step_def.get("title"),
        }
        # 动作可在 checkpoint["gate_payload"] 预置业务上下文（如实验 id + 预算摘要）
        extra_payload = checkpoint.get("gate_payload")
        if isinstance(extra_payload, dict):
            payload = extra_payload | payload
        gate = Gate(
            project_id=run.project_id,
            kind=str(step_def["requires_gate"]),
            payload=payload,
            requested_by=f"voyage:{run.kind}",
        )
        session.add(gate)
        await session.flush()
        gates[str(node.id)] = {"gate_id": str(gate.id)}
        checkpoint["gates"] = gates
        run.checkpoint = checkpoint
        await session.commit()
        await self._emit_log(
            run, f"步骤 {node_index} 需要 {gate.kind} 人工审批，任务暂停", level="gate"
        )
        await self._emit_notify(
            run.created_by,
            {
                "type": "gate.created",
                "gate": {
                    "id": str(gate.id),
                    "project_id": str(gate.project_id),
                    "kind": gate.kind,
                    "status": gate.status,
                    "payload": gate.payload,
                    "requested_by": gate.requested_by,
                    "created_at": gate.created_at.isoformat() if gate.created_at else None,
                },
            },
        )
        await self._set_status(session, run, "paused_gate")
        return False

    # ---- 执行 + 验证 ----

    async def _execute_and_verify(
        self,
        session: AsyncSession,
        run: VoyageRun,
        step_def: dict[str, Any],
        step_row: VoyageStep,
    ) -> bool:
        """执行 + 验证一个节点。返回 False 表示动作主动提问、任务已暂停。"""
        # 注入点①：把未消费的用户建议注入本步骤 params（消费标记与 running 同一事务，
        # resume 重放天然幂等——建议随步骤持久化，不会二次注入）
        guidance_msgs = await self._drain_user_messages(session, run)
        if guidance_msgs:
            params = dict(step_row.params or {})
            params["user_guidance"] = list(params.get("user_guidance") or []) + [
                m.text for m in guidance_msgs
            ]
            step_row.params = params
            step_def["params"] = params  # step_def 在本次调用前构建，需同步
            messages_service.mark_chat_consumed(guidance_msgs, step_id=step_row.id)
        step_row.status = "running"
        step_row.attempt = step_row.attempt + 1
        step_row.started_at = utcnow()
        await session.commit()
        await self._emit_step(run, step_row)
        if guidance_msgs:
            await self._post_agent_message(
                session,
                run,
                kind="info",
                **_info("info.guidance_for_step", n=len(guidance_msgs), step=_step_name(step_row)),
                step_id=step_row.id,
            )
        retry_note = f"（第 {step_row.attempt} 次尝试）" if step_row.attempt > 1 else ""
        await self._emit_log(
            run,
            f"▶ 执行 第 {run.cursor + 1} 步：{step_row.title}{retry_note}",
            level="step",
            step_id=step_row.id,
        )

        checkpoint = await ensure_voyage_evidence_snapshot(
            session,
            run=run,
            checkpoint=dict(run.checkpoint or {}),
        )
        if checkpoint != dict(run.checkpoint or {}):
            run.checkpoint = checkpoint
            await session.commit()

        # 动作拿到的是深拷贝。checkpoint 是普通 JSON 列，SQLAlchemy 靠「新值 != 旧值」
        # 判断要不要写库；动作就地改嵌套字典（checkpoint["discovery"]["ideas"][...] = ...）
        # 时，浅拷贝让旧值跟着一起变，两边永远相等，这一步的 checkpoint 就不落库——
        # 只有碰巧同一步还加了顶层键、或随后有计划调整时才被顺带写进去。
        ctx = ActionContext(
            run=run,
            llm=self._llm,
            checkpoint=copy.deepcopy(checkpoint),
            bus=self._bus,
            step_id=step_row.id,
        )
        observation = await self.helm.execute(ctx, step_def)
        run.checkpoint = dict(ctx.checkpoint)
        snapshot = ctx.checkpoint.get("ai_evidence")
        manifest = snapshot.get("manifest") if isinstance(snapshot, dict) else []
        step_row.observation = attach_observation_evidence(observation, manifest or [])
        step_row.finished_at = utcnow()
        action_usage = observation.get("usage") if isinstance(observation, dict) else None
        await session.commit()
        await self._emit_step(run, step_row)

        # 动作主动提问（observation["ask"]，与 plan_signal 同族约定）：不进验证、
        # 不消耗尝试预算，节点回 pending 等回答后重跑（回答文本经建议消息注入 params）
        ask_req = observation.get("ask") if isinstance(observation, dict) else None
        if isinstance(ask_req, dict) and ask_req.get("question"):
            self._archive_attempt(step_row)  # 留痕：这次尝试以提问收场
            step_row.status = "pending"
            step_row.attempt = max(0, step_row.attempt - 1)
            await session.commit()
            await self._emit_step(run, step_row)
            context = ask_req.get("context")
            options = ask_req.get("options")
            await self._raise_ask(
                session,
                run,
                ask_kind=str(ask_req.get("ask_kind") or "action_ask"),
                question=str(ask_req["question"]),
                context=context if isinstance(context, dict) else None,
                options=options if isinstance(options, list) else _ASK_OPTIONS["continue_abort"],
                step=step_row,
            )
            return False

        await self._set_status(session, run, "verifying")
        verdict, verify_usage = await self.sextant.verify(run, step_def, observation)
        step_row.verdict = verdict
        step_row.status = "passed" if verdict.get("passed") else "failed"
        passed = bool(verdict.get("passed"))
        reason = str(verdict.get("reason") or "")
        await self._emit_log(
            run,
            f"{'✓ 通过' if passed else '✗ 未通过'}：{step_row.title}"
            + (f" — {reason}" if reason else ""),
            level="success" if passed else "error",
            step_id=step_row.id,
        )
        if passed and "auto_retry" in (run.checkpoint or {}):
            # 往前走了一步：之前那次故障算过去了，下次再出临时性故障重新从 1 分钟数起
            checkpoint = dict(run.checkpoint or {})
            clear_auto_retry(checkpoint)
            run.checkpoint = checkpoint
        step_row.tokens = self._sum_usage(action_usage or {}, verify_usage)
        self._archive_attempt(step_row)
        self._accumulate_usage(run, step_row.tokens)
        # observation 未携带 usage 的动作（如 wiki 批处理）绕过了上面的累计，
        # 以 LLMUsage 明细（router 记账，含 voyage_id）为准刷新 run.usage
        await self._refresh_usage_from_ledger(session, run)
        await session.commit()
        await self._emit_step(run, step_row)
        return True

    @staticmethod
    def _archive_attempt(step_row: VoyageStep) -> None:
        """每次尝试完整归档（docs/task-system.md §7（原 voyage-loop.md §4）：审计留痕一律落库）。"""
        archive = list(step_row.attempts or [])
        archive.append(
            {
                "attempt": step_row.attempt,
                "observation": step_row.observation,
                "verdict": step_row.verdict,
                "tokens": step_row.tokens,
                "started_at": step_row.started_at.isoformat() if step_row.started_at else None,
                "finished_at": step_row.finished_at.isoformat() if step_row.finished_at else None,
            }
        )
        step_row.attempts = archive

    @staticmethod
    def _sum_usage(*usages: dict[str, Any]) -> dict[str, int]:
        total = {"prompt_tokens": 0, "completion_tokens": 0}
        for usage in usages:
            total["prompt_tokens"] += int(usage.get("prompt_tokens", 0) or 0)
            total["completion_tokens"] += int(usage.get("completion_tokens", 0) or 0)
        return total

    @staticmethod
    async def _refresh_usage_from_ledger(session: AsyncSession, run: VoyageRun) -> None:
        row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(LLMUsage.prompt_tokens), 0),
                    func.coalesce(func.sum(LLMUsage.completion_tokens), 0),
                ).where(LLMUsage.voyage_id == run.id)
            )
        ).one()
        prompt, completion = int(row[0]), int(row[1])
        current = run.usage or {}
        # 取两者较大值：明细表可能缺少未走 router 的估算，累计值可能缺少批处理动作
        prompt = max(prompt, int(current.get("prompt_tokens", 0)))
        completion = max(completion, int(current.get("completion_tokens", 0)))
        run.usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }

    @staticmethod
    def _accumulate_usage(run: VoyageRun, tokens: dict[str, int]) -> None:
        usage = dict(run.usage or {})
        prompt = int(usage.get("prompt_tokens", 0)) + tokens["prompt_tokens"]
        completion = int(usage.get("completion_tokens", 0)) + tokens["completion_tokens"]
        run.usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }

    @staticmethod
    def _budget_exceeded(run: VoyageRun) -> bool:
        budget = run.budget or {}
        max_tokens = budget.get("max_tokens")
        if not max_tokens:
            return False
        return int((run.usage or {}).get("total_tokens", 0)) >= int(max_tokens)

    @staticmethod
    def _budget_finishing_steps(run: VoyageRun, rows: list[VoyageStep]) -> list[VoyageStep]:
        """预算耗尽时应放行的收尾步骤（docs/task-system.md §7（原 voyage-loop.md §5.4））：
        1. 显式 `wrapup=True` 的待办步骤（summarize / report / 终编译）；
        2. 都没有、但已有步骤完成过 → 最后一个待办步骤作**隐式收尾**（跑完它才有产出，
           兼容 wrapup 标记出现前创建的旧 run：如 debate 已跑完、summarize 无标记）；
        3. 什么都没完成 → 空（真暂停，不伪造产出）。
        """
        pending = [r for r in rows if r.status not in ("passed", "obsolete")]
        explicit = [r for r in pending if _is_wrapup(_step_def_from_row(r, run.plan))]
        if explicit:
            return explicit
        if pending and any(r.status == "passed" for r in rows):
            return [pending[-1]]
        return []

    # ---- 失败分派（docs/task-system.md §7（原 voyage-loop.md §5.1））----

    async def _handle_failure(
        self,
        session: AsyncSession,
        run: VoyageRun,
        node: VoyageStep,
        node_index: int,
        step_def: dict[str, Any],
    ) -> bool:
        """验证失败后的分派。返回 True 表示可继续循环，False 表示已停。"""
        diagnosis = str((node.verdict or {}).get("reason", ""))
        is_execution_error = bool((node.observation or {}).get("error"))
        # 临时性故障（网络、超时、限流、模型服务繁忙、本地库正忙）：原地重试用完之后，
        # 换计划、问人都没用，各模式一律停到 paused_error 等自动重试（1/5/20 分钟）。
        # on_failure="fail" 的步骤除外——它们声明了失败要人拍板（盲目重跑烧算力）。
        wait_and_retry = self._failure_is_transient(node) and step_def.get("on_failure") != "fail"

        # 执行类错误（工具/网络/代码异常）在节点尝试预算内原地重试（临时性故障也是：
        # 并发调用里偶尔一次 429，立刻再试多半就好了）；判断类失败（校验未过）重试
        # 无意义，直接进入分派
        if is_execution_error and node.attempt < self._max_attempts(run, node):
            params = dict(node.params or {})
            params["diagnosis"] = diagnosis[:2000]
            node.params = params
            node.status = "pending"
            await session.commit()
            await self._emit_log(
                run,
                f"步骤 {node_index} 执行出错，第 {node.attempt + 1} 次尝试（带诊断重试）",
                level="plan",
            )
            return True

        # on_failure="fail" 步骤（如 experiment 的 smoke/run：盲目重跑烧算力）：
        # 不自动重规划，但也不再打死任务——转成向用户提问，等人拍板
        # （重试 / 换方案 / 放弃）。无人值守 run 降级 paused_error（可 resume）。
        if step_def.get("on_failure") == "fail":
            await self._emit_log(run, f"步骤失败（不自动重试）：{diagnosis}", level="error")
            attempts_note: dict[str, Any] | str = (
                coded("ask.attempts_note", n=node.attempt) if node.attempt > 1 else ""
            )
            # 临时性故障的原始报错（整段 HTTP 响应）不进问题正文，留在 context 里
            reason: dict[str, Any] | str = diagnosis[:500]
            failure = self._step_failure(node)
            if failure is not None and failure.get("transient") is True:
                reason = str(
                    failure.get("user_message")
                    or MESSAGES.get(str(failure.get("code")))
                    or MESSAGES["UPSTREAM_UNAVAILABLE"]
                )
                reason = error_message_i18n(reason) or reason
            await self._raise_ask(
                session,
                run,
                ask_kind="fatal_step",
                **_ask(
                    "ask.fatal_step", step=_step_name(node), attempts=attempts_note, reason=reason
                ),
                context={
                    "step_title": node.title,
                    "diagnosis": diagnosis[:2000],
                    "attempt": node.attempt,
                },
                options=_ASK_OPTIONS["fatal_step"],
                step=node,
            )
            return False

        if wait_and_retry:
            error = self._step_error(node, diagnosis)
            await self._pause_on_error(session, run, error, announce_step=node)
            return False

        if run.mode == "pipeline":
            # 确定性管线不经 LLM 重规划：暂停等人工（修复代码后可从断点重试，
            # 前面步骤的成果不作废）。语义保持 paused_error（多为无人值守 cron，
            # reclaim 机制依赖它），但补一条 info 消息让对话流里也看得到诊断。
            await self._emit_log(run, f"步骤失败，任务暂停等待人工处理：{diagnosis}", level="error")
            error = self._step_error(node, diagnosis)
            if self._step_raised(node):
                # 动作抛了异常：诊断是原始报错，对话流里只说归好类的那句话
                await self._pause_on_error(session, run, error, announce_step=node)
                return False
            # 动作自己写的错误说明 / 验收没过的理由：本来就是写给人看的
            await self._post_agent_message(
                session,
                run,
                kind="info",
                **_info(
                    "info.step_failed_paused", step=_step_name(node), diagnosis=diagnosis[:500]
                ),
                step_id=node.id,
            )
            await self._pause_on_error(session, run, error)
            return False

        if run.mode == "template":
            # 模板骨架：确定性重规划分支表（idea_proposal），LLM 尾部替换兜底
            return await self._replan(session, run, node, step_def)
        # loop：失败回灌 Navigator 做计划编辑（阶段 D）
        return await self._navigator_edit(session, run, node, step_def)

    @staticmethod
    def _step_failure(node: VoyageStep) -> dict[str, Any] | None:
        """动作抛异常时 Helm 归好类的记录（code / transient / user_message）；没抛异常为 None。"""
        observation = node.observation if isinstance(node.observation, dict) else {}
        failure = observation.get("failure")
        return failure if observation.get("error") and isinstance(failure, dict) else None

    @classmethod
    def _step_raised(cls, node: VoyageStep) -> bool:
        return cls._step_failure(node) is not None

    @classmethod
    def _failure_is_transient(cls, node: VoyageStep) -> bool:
        failure = cls._step_failure(node)
        return failure is not None and failure.get("transient") is True

    @staticmethod
    def _step_error(node: VoyageStep, diagnosis: str) -> dict[str, Any]:
        """失败步骤 → ``last_error`` 记录。

        动作抛了异常：Helm 已经在 observation.failure 里归好类（code / transient）；
        动作自己返回 error 而没抛异常：归不了类，按需要人处理算；
        没有执行错误、是验收没过：重试也是同样的结果，同样需要人处理。
        """
        observation = node.observation if isinstance(node.observation, dict) else {}
        failure = observation.get("failure")
        failure = failure if isinstance(failure, dict) else {}
        message: str | None = None
        if observation.get("error"):
            code = str(failure.get("code") or "STEP_FAILED")
            transient = failure.get("transient") is True
            if code == "DB_BUSY":  # 原始报错带着整条 SQL：只留开头那句
                diagnosis = diagnosis.split("[SQL:", 1)[0].strip()[:DB_BUSY_DETAIL_CHARS]
            raw_message = failure.get("user_message")
            message = raw_message if isinstance(raw_message, str) and raw_message else None
        else:
            code, transient = "CHECK_FAILED", False
        return error_record(
            code,
            transient=transient,
            source="action",
            detail=diagnosis,
            message=message,
            step_id=node.id,
            step_title=node.title,
        )

    async def _pause_on_error(
        self,
        session: AsyncSession,
        run: VoyageRun,
        error: dict[str, Any],
        *,
        announce_step: VoyageStep | None = None,
    ) -> None:
        """停到 paused_error，原因存进 checkpoint["last_error"]（界面与自动重试都读它）。

        临时性故障顺手排好下一次自动重试（1 / 5 / 20 分钟），由定时任务到点续跑。
        ``announce_step``：在对话流里播报一句（:func:`pause_notice`：何时自动重试 / 已经
        停下等人），挂在这一步上；原始报错只进消息的 payload。"""
        checkpoint = dict(run.checkpoint or {})
        checkpoint["last_error"] = error
        schedule_auto_retry(checkpoint, error)
        run.checkpoint = checkpoint
        await session.commit()
        if announce_step is not None:
            notice, notice_payload = pause_notice_message(error, checkpoint)
            await self._emit_log(run, notice, level="error", step_id=announce_step.id)
            await self._post_agent_message(
                session,
                run,
                kind="info",
                text=notice,
                payload=notice_payload,
                step_id=announce_step.id,
            )
        await self._set_status(session, run, "paused_error")

    # ---- 计划编辑（loop 模式失败回灌 + plan_signal 分支表，docs/task-system.md §7）----

    @staticmethod
    def _plan_state_summary(rows: list[VoyageStep]) -> str:
        """给 Navigator 的计划状态摘要：尾部节点全量、更早的压缩计数（防 context rot）。"""
        lines: list[str] = []
        tail = rows[-8:]
        if len(rows) > len(tail):
            passed = sum(1 for r in rows[: len(rows) - len(tail)] if r.status == "passed")
            lines.append(f"（更早 {len(rows) - len(tail)} 步省略，其中 {passed} 步已通过）")
        for r in tail:
            reason = str((r.verdict or {}).get("reason") or "")[:120]
            suffix = f"：{reason}" if reason else ""
            lines.append(f"- id={r.id} [{r.status}] {r.title}（{r.action}）{suffix}")
        return "\n".join(lines)

    async def _regen_plan_snapshot(self, session: AsyncSession, run: VoyageRun) -> None:
        """run.plan 快照单向派生自活动节点行（节点表是唯一真源）。"""
        rows = await self._active_rows(session, run)
        run.plan = [_step_def_from_row(r, None) for r in rows]

    @staticmethod
    def _record_plan_event(
        run: VoyageRun,
        *,
        source: str,
        reason: str,
        added: int,
        obsoleted: int,
        trigger_step: str | None,
    ) -> None:
        """计划调整留痕进 checkpoint["plan_history"]（SSE log 不持久，因果叙事必须落库）。

        source: signal（执行结果规则分支）| navigator（AI 调整）| template（模板分支）。
        """
        checkpoint = dict(run.checkpoint or {})
        history = list(checkpoint.get("plan_history") or [])
        history.append(
            {
                "iteration": run.plan_iteration,
                "source": source,
                "reason": reason[:500],
                "added": added,
                "obsoleted": obsoleted,
                "trigger_step": trigger_step,
                "at": utcnow().isoformat(),
            }
        )
        checkpoint["plan_history"] = history
        run.checkpoint = checkpoint

    async def _apply_signal_edits(
        self, session: AsyncSession, run: VoyageRun, node: VoyageStep
    ) -> None:
        """节点通过后消费 observation.plan_signal：kind 确定性分支表 → 计划编辑。

        能写成规则的决策不问 LLM（docs/task-system.md §7（原 voyage-loop.md §5.3））；分支表自带幂等
        （待办节点已存在则返回 None，防 resume 重放导致重复追加）。
        """
        signal = (node.observation or {}).get("plan_signal")
        builder = SIGNAL_TABLES.get(run.kind)
        if not isinstance(signal, dict) or builder is None:
            return
        rows = await self._active_rows(session, run)
        edit = builder(signal, rows)
        if not edit or edit.get("finish") or not edit.get("edits"):
            return
        added = await self._apply_plan_edit(session, run, edit, anchor=node)
        run.plan_iteration = run.plan_iteration + 1
        self._record_plan_event(
            run,
            source="signal",
            reason=str(edit.get("reason") or ""),
            added=added,
            obsoleted=0,
            trigger_step=node.title,
        )
        await self._regen_plan_snapshot(session, run)
        await session.commit()
        await self._emit_log(
            run,
            f"计划已按执行结果调整：{edit.get('reason') or ''}（新增 {added} 步）",
            level="plan",
        )

    async def _apply_plan_edit(
        self,
        session: AsyncSession,
        run: VoyageRun,
        edit: dict[str, Any],
        *,
        anchor: VoyageStep | None,
    ) -> int:
        """应用一次已通过 schema 校验的计划编辑；引用非法抛 PlanEditError。

        应用期不变量（docs/task-system.md §7（原 voyage-loop.md §5.3））：只能编辑/作废非终态节点，
        插入位置必须在当前执行点之后；seq 只增不改，rank 取间隙值。
        返回新增节点数；调用方负责 commit 与快照重生成。
        """
        rows = await self._active_rows(session, run)
        by_id = {str(r.id): r for r in rows}
        max_passed_rank = max((r.rank for r in rows if r.status == "passed"), default=-1.0)
        max_seq = (
            await session.execute(
                select(func.coalesce(func.max(VoyageStep.seq), -1)).where(
                    VoyageStep.run_id == run.id
                )
            )
        ).scalar_one()
        next_seq = int(max_seq) + 1
        added = 0
        for op in edit["edits"]:
            if op["op"] == "add_nodes":
                if op.get("insert_after"):
                    anchor_row = by_id.get(str(op["insert_after"]))
                    if anchor_row is None:
                        raise PlanEditError(f"insert_after 引用不存在的步骤：{op['insert_after']}")
                    if anchor_row.rank < max_passed_rank:
                        raise PlanEditError("插入位置必须在当前执行点之后")
                    base = anchor_row.rank
                elif anchor is not None:
                    base = anchor.rank  # 缺省：失败/信号节点的位置
                else:
                    base = max((r.rank for r in rows), default=0.0)
                following = min((r.rank for r in rows if r.rank > base), default=None)
                nodes = op["nodes"]
                gap = (following - base) / (len(nodes) + 1) if following is not None else _RANK_GAP
                for i, node_def in enumerate(nodes):
                    session.add(
                        self._new_step_row(
                            run, seq=next_seq, rank=base + gap * (i + 1), step_def=node_def
                        )
                    )
                    next_seq += 1
                    added += 1
            elif op["op"] == "update_node":
                row = by_id.get(str(op["step_id"]))
                if row is None:
                    raise PlanEditError(f"update_node 引用不存在的步骤：{op['step_id']}")
                if row.status == "passed":
                    # 「修改已通过的步骤」的真实语义 = 带新参数重跑：自动降级为
                    # 克隆新增（线上实测 navigator 把"重新执行建环境"表达成
                    # update_node 已通过的 setup 节点，一律拒绝只会逼它绕路或放弃）。
                    patch = op["patch"]
                    clone_def = {
                        "title": str(patch.get("title") or f"重跑：{row.title}")[:255],
                        "action": row.action,
                        "params": dict(row.params or {}) | dict(patch.get("params") or {}),
                        "acceptance": patch.get("acceptance") or (row.acceptance or {}).get("text"),
                        "checks": patch.get("checks") or (row.acceptance or {}).get("checks"),
                        "requires_gate": None,  # 重跑不再重复人工审批
                        "on_failure": (row.provenance or {}).get("on_failure"),
                        "budget": row.budget,
                    }
                    base = anchor.rank if anchor is not None else max_passed_rank
                    following = min((r.rank for r in rows if r.rank > base), default=None)
                    gap = (following - base) / 2 if following is not None else _RANK_GAP
                    session.add(
                        self._new_step_row(run, seq=next_seq, rank=base + gap, step_def=clone_def)
                    )
                    next_seq += 1
                    added += 1
                    continue
                patch = op["patch"]
                if "params" in patch:
                    row.params = dict(row.params or {}) | dict(patch["params"])
                if "title" in patch:
                    row.title = str(patch["title"])[:255]
                if "acceptance" in patch or "checks" in patch:
                    acc = dict(row.acceptance or {})
                    if "acceptance" in patch:
                        acc["text"] = patch["acceptance"]
                    if "checks" in patch:
                        acc["checks"] = patch["checks"]
                    row.acceptance = acc
            else:  # obsolete_nodes
                for step_id in op["step_ids"]:
                    row = by_id.get(str(step_id))
                    if row is None or row.status == "passed":
                        raise PlanEditError(f"obsolete_nodes 只能作废未完成步骤：{step_id}")
                    row.status = "obsolete"
        return added

    async def _navigator_edit(
        self,
        session: AsyncSession,
        run: VoyageRun,
        failed_node: VoyageStep,
        failed_step: dict[str, Any],
        *,
        user_guidance: str | None = None,
        ignore_limit: bool = False,
        consume_ask: Any = None,
    ) -> bool:
        """loop 模式失败回灌：Navigator 产出计划编辑。返回 True 表示可继续循环。

        死路不再 paused_error 硬停，转成向用户提问（无人值守 run 降级）：
        - 计划调整达上限 → 问「继续/收尾/放弃」（回答会把计数清零）；
        - Navigator finish/noop / 输出非法 / 编辑被拒 → 问用户要更具体的指示。
        ``user_guidance``/``ignore_limit``/``consume_ask`` 供 ask 消费路径复用：
        用户明确要求换方案时不受次数限制，且 ask 的消费标记与编辑生效同一事务。
        """
        checkpoint = dict(run.checkpoint or {})
        diagnosis = str((failed_node.verdict or {}).get("reason", ""))
        # 签名感知：只有「同一错误连续多次调整仍未解决」才打断用户；错误在变=有进展
        replans, replan_sig, sig_repeated = _replan_progress(checkpoint, diagnosis)
        if not ignore_limit and replans >= MAX_REPLANS:
            await self._emit_log(
                run, f"同一问题连续 {MAX_REPLANS} 次计划调整仍未解决", level="error"
            )
            await self._raise_ask(
                session,
                run,
                ask_kind="no_progress",
                **_ask("ask.no_progress_edit", n=MAX_REPLANS, diagnosis=diagnosis[:300]),
                context={"diagnosis": diagnosis[:2000], "replans": replans},
                options=_ASK_OPTIONS["no_progress"],
                step=failed_node,
            )
            return False

        await self._set_status(session, run, "replanning")
        rows = await self._active_rows(session, run)
        failed_def = dict(failed_step) | {"step_id": str(failed_node.id)}
        # 注入点②：计划调整时把未消费的用户建议交给 Navigator（标记与编辑生效同一事务；
        # LLM 失败 / 编辑被拒时不标记，建议留在队列等下一个决策点）
        guidance_msgs = await self._drain_user_messages(session, run)
        combined_guidance = (
            "\n".join(filter(None, [messages_service.guidance_text(guidance_msgs), user_guidance]))
            or None
        )
        # 同签名重复时明确告诉 Navigator：上次的编辑没改变故障面，必须换思路
        nav_diagnosis = diagnosis + _ZERO_PROGRESS_DIRECTIVE if sig_repeated else diagnosis
        # 只接 NavigatorError（输出不合格）。Navigator 自己的模型调用失败（503、超时）
        # 故意不接：冒到 run()/resume() 的兜底停到 paused_error，临时性的照样排自动重试，
        # 不会因为模型繁忙就问用户要指示（_plan / _replan / _extend_plan_from_user 同理）
        try:
            edit = await self.navigator.on_result(
                run,
                failed_def,
                nav_diagnosis,
                self._plan_state_summary(rows),
                user_guidance=combined_guidance,
            )
        except NavigatorError as e:
            await self._emit_log(run, f"计划调整失败：{e}", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="replan_error",
                **_ask("ask.replan_error"),
                context={"error": str(e), "diagnosis": diagnosis[:1000]},
                options=_ASK_OPTIONS["continue_abort"],
                step=failed_node,
            )
            return False

        if edit.get("finish") or not edit.get("edits"):
            reason = str(edit.get("reason") or "noop")
            await self._emit_log(run, f"AI 认为不必再调整（{reason}），等你裁决", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="no_progress",
                **_ask("ask.no_adjust", reason=reason[:300]),
                context={"navigator_reason": reason, "diagnosis": diagnosis[:1000]},
                options=_ASK_OPTIONS["no_progress"],
                step=failed_node,
            )
            return False

        try:
            added = await self._apply_plan_edit(session, run, edit, anchor=failed_node)
        except PlanEditError as e:
            await self._emit_log(run, f"计划编辑被拒绝：{e}", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="replan_error",
                **_ask("ask.plan_edit_rejected"),
                context={"error": str(e), "diagnosis": diagnosis[:1000]},
                options=_ASK_OPTIONS["continue_abort"],
                step=failed_node,
            )
            return False

        # 失败节点归档（保留失败态）后自动作废——Navigator 只需给出替代/补充步骤
        replaced = list(checkpoint.get("replaced_steps") or [])
        replaced.append(_serialize_step(failed_node))
        failed_node.status = "obsolete"
        checkpoint["replaced_steps"] = replaced
        checkpoint["replans"] = replans + 1
        checkpoint["replan_signature"] = replan_sig
        run.checkpoint = checkpoint
        run.plan_iteration = run.plan_iteration + 1
        obsoleted = 1 + sum(
            len(op.get("step_ids") or []) for op in edit["edits"] if op["op"] == "obsolete_nodes"
        )
        self._record_plan_event(
            run,
            source="navigator",
            reason=str(edit.get("reason") or "") or diagnosis,
            added=added,
            obsoleted=obsoleted,
            trigger_step=failed_node.title,
        )
        if guidance_msgs:
            messages_service.mark_chat_consumed(guidance_msgs, step_id=failed_node.id)
        if consume_ask is not None:
            consume_ask.status = "consumed"
        await self._regen_plan_snapshot(session, run)
        await session.commit()
        if guidance_msgs:
            await self._post_agent_message(
                session,
                run,
                kind="info",
                **_info("info.guidance_for_plan_edit", n=len(guidance_msgs)),
                step_id=failed_node.id,
            )
        await self._emit_log(
            run,
            f"第 {replans + 1} 次计划调整完成（{edit.get('reason') or ''}，"
            f"新增 {added} 步，诊断：{diagnosis}）",
            level="plan",
        )
        await self._set_status(session, run, "executing")
        return True

    # ---- 重规划（template 模式：确定性分支表 + LLM 尾部替换兜底）----

    async def _replan(
        self,
        session: AsyncSession,
        run: VoyageRun,
        failed_node: VoyageStep,
        failed_step: dict[str, Any],
    ) -> bool:
        """验证失败后重规划（template 模式）。返回 True 表示可继续循环，False 表示已停。

        旧尾部节点标 obsolete 留痕（不删行），新节点按 rank 间隙追加，
        run.plan 快照由节点行重新派生。
        """
        checkpoint = dict(run.checkpoint or {})
        diagnosis = str((failed_node.verdict or {}).get("reason", ""))
        # 签名感知（同 _navigator_edit）：错误在变=有进展，不打断用户
        replans, replan_sig, sig_repeated = _replan_progress(checkpoint, diagnosis)
        if replans >= MAX_REPLANS:
            await self._emit_log(run, f"同一问题连续 {MAX_REPLANS} 次重规划仍未解决", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="no_progress",
                **_ask("ask.no_progress_replan", n=MAX_REPLANS, diagnosis=diagnosis[:300]),
                context={"diagnosis": diagnosis[:2000], "replans": replans},
                options=_ASK_OPTIONS["no_progress"],
                step=failed_node,
            )
            return False

        await self._set_status(session, run, "replanning")
        # 注入点②（template 同 loop）：用户建议交给重规划，失败不标记消费
        guidance_msgs = await self._drain_user_messages(session, run)
        user_guidance = messages_service.guidance_text(guidance_msgs) or None
        nav_diagnosis = diagnosis + _ZERO_PROGRESS_DIRECTIVE if sig_repeated else diagnosis
        try:
            new_tail = await self.navigator.replan(
                run, failed_step, nav_diagnosis, user_guidance=user_guidance
            )
        except NavigatorError as e:
            await self._emit_log(run, f"重规划失败：{e}", level="error")
            await self._raise_ask(
                session,
                run,
                ask_kind="replan_error",
                **_ask("ask.replan_failed"),
                context={"error": str(e), "diagnosis": diagnosis[:1000]},
                options=_ASK_OPTIONS["continue_abort"],
                step=failed_node,
            )
            return False

        # 失败节点起的旧尾部整体作废（留痕；失败节点本身归档进 checkpoint 兼容回放）
        rows = await self._active_rows(session, run)
        tail = [r for r in rows if (r.rank, r.seq) >= (failed_node.rank, failed_node.seq)]
        for row in tail:
            row.status = "obsolete"
        replaced = list(checkpoint.get("replaced_steps") or [])
        replaced.append(_serialize_step(failed_node))
        checkpoint["replaced_steps"] = replaced
        checkpoint["replans"] = replans + 1
        checkpoint["replan_signature"] = replan_sig
        run.checkpoint = checkpoint
        run.plan_iteration = run.plan_iteration + 1

        # 新节点追加：seq 只增不改，rank 从失败节点位置继续
        max_seq = (
            await session.execute(
                select(func.coalesce(func.max(VoyageStep.seq), -1)).where(
                    VoyageStep.run_id == run.id
                )
            )
        ).scalar_one()
        for i, step_def in enumerate(new_tail):
            session.add(
                self._new_step_row(
                    run,
                    seq=int(max_seq) + 1 + i,
                    rank=failed_node.rank + i * _RANK_GAP,
                    step_def=step_def,
                )
            )
        self._record_plan_event(
            run,
            source="template",
            reason=diagnosis or "步骤未通过，按模板分支重排剩余步骤",
            added=len(new_tail),
            obsoleted=len(tail),
            trigger_step=failed_node.title,
        )
        if guidance_msgs:
            messages_service.mark_chat_consumed(guidance_msgs, step_id=failed_node.id)
        # run.plan 快照单向派生：已通过前缀 + 新尾部
        passed_defs = [_step_def_from_row(r, run.plan) for r in rows if r.status == "passed"]
        run.plan = passed_defs + list(new_tail)
        await session.commit()
        if guidance_msgs:
            await self._post_agent_message(
                session,
                run,
                kind="info",
                **_info("info.guidance_for_replan", n=len(guidance_msgs)),
                step_id=failed_node.id,
            )
        await self._emit_log(
            run,
            f"第 {replans + 1} 次重规划完成，剩余 {len(new_tail)} 步（诊断：{diagnosis}）",
            level="plan",
        )
        await self._set_status(session, run, "executing")
        return True
