"""Voyage schema（docs/task-system.md §7（原 api-m1.md §3））。"""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.llm.budgets import DISCOVERY_DEFAULT_EXPANSIONS
from app.core.texts import (
    error_message_i18n,
    localize,
    localized_message_text,
    localized_verdict,
    step_label,
    task_label,
)

# 通用创建入口开放的 kind：demo（M1 演示）+ discovery（#642 树搜索探索）。
# 其余 kind（experiment/writing/…）各有业务入口与专属校验，不走这里。
VoyageKind = Literal["demo", "discovery"]

# discovery 每轮扩展最多 4 个新节点、每个约 4 次模型调用，上限防手滑填个大数烧钱
MAX_DISCOVERY_EXPANSIONS = 10


class VoyageCreate(BaseModel):
    kind: VoyageKind
    project_id: uuid.UUID
    goal: str = Field(min_length=1)
    params: dict[str, Any] | None = None  # 可含 {"budget": {"max_tokens": ...}}

    @model_validator(mode="after")
    def _normalize_discovery_params(self) -> "VoyageCreate":
        """discovery 的参数在创建时就定形（引擎只读 checkpoint.params，不再兜底）：
        direction 必填；library_id 必填（#648：四段假设管线的检索/接地边界就是
        这个库，没有库的 discovery 无从接地——可见性由 API 层校验）；
        max_expansions 默认 4（0..MAX，整数）；tournament 默认 False——True 时
        每轮扩展后对头部假设跑两两对比锦标赛、按胜率混合重排 score（#653），
        深度换成本，默认关；emit_ideas 默认 True——汇总之后把留下来的假设写成
        课题里的想法（discovery.write_ideas）。"""
        if self.kind != "discovery":
            return self
        params = dict(self.params or {})
        direction = str(params.get("direction") or "").strip()
        if not direction:
            raise ValueError("discovery 任务需要 params.direction（研究方向）")
        params["direction"] = direction
        try:
            params["library_id"] = str(uuid.UUID(str(params.get("library_id"))))
        except (TypeError, ValueError):
            raise ValueError("discovery 任务需要 params.library_id（关联文献库）") from None
        raw = params.get("max_expansions", DISCOVERY_DEFAULT_EXPANSIONS)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("max_expansions 必须是整数")
        if not 0 <= raw <= MAX_DISCOVERY_EXPANSIONS:
            raise ValueError(f"max_expansions 必须在 0..{MAX_DISCOVERY_EXPANSIONS} 之间")
        params["max_expansions"] = raw
        params["tournament"] = bool(params.get("tournament", False))
        # 探索结束后把留下来的假设写成想法（默认写；显式 false 才只留树）
        params["emit_ideas"] = params.get("emit_ideas") is not False
        self.params = params
        return self


class VoyageStepRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    seq: int  # 创建序（不可变锚点）
    rank: float = 0.0  # 清单序 = 执行序（计划调整插入取间隙值）
    attempt: int = 0  # 尝试次数（>1 = 带诊断重试过）
    title: str
    action: str
    params: dict[str, Any] | None
    # 结构化验收 {text: str|None, checks: [...]|None}：这一步"怎样算通过"
    acceptance: dict[str, Any] | None = None
    # 闸门类型（需要人工审批的步骤）
    requires_gate: str | None = None
    # 溯源 {plan_iteration, ...}：第几次计划调整创建了它（0 = 初始计划）
    provenance: dict[str, Any] | None = None
    observation: dict[str, Any] | None
    verdict: dict[str, Any] | None  # null | {passed, reason}
    status: str
    tokens: dict[str, Any] | None
    # 每次尝试的完整归档 [{attempt, observation, verdict, tokens, started_at, finished_at}]
    attempts: list[Any] | None = None
    started_at: datetime | None
    finished_at: datetime | None
    # 步骤的名字（core/texts.py）：{code: "step.<动作名>[.变体]", params: {round?, section?}}；
    # 动作不认得（模型自己起的步骤）为 null，界面用 title。verdict 里另带 i18n
    label: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _localize(self) -> "VoyageStepRead":
        self.label = step_label(self.action, self.title)
        self.verdict = localized_verdict(self.verdict)
        return self


class VoyageErrorRead(BaseModel):
    """任务为什么停在 paused_error（引擎写进 checkpoint["last_error"]）。"""

    # 稳定的错误码，界面按它出文案：NETWORK / TIMEOUT / RATE_LIMITED /
    # UPSTREAM_UNAVAILABLE / DB_BUSY / AUTH / BAD_REQUEST / NOT_CONFIGURED / REFUSAL /
    # INVALID_OUTPUT / MISSING_PREREQUISITE / INTERNAL / STEP_FAILED / CHECK_FAILED /
    # NEEDS_USER / NO_PROGRESS（类型化的模型错误会带它自己的 code）
    code: str
    message: str  # 给人看的一句话（兜底文案）
    detail: str = ""  # 原始报错，排查用
    transient: bool = False  # 像不像临时性故障（网络、超时、限流、对方服务故障）
    # 出错位置：planner | verifier | action | driver | reconcile
    source: str | None = None
    at: datetime | None = None
    step_id: uuid.UUID | None = None
    step_title: str | None = None
    # message 的 code + 参数（core/texts.py）；异常自己写的说明认不出时为 null
    message_i18n: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _localize(self) -> "VoyageErrorRead":
        if self.message_i18n is None:
            self.message_i18n = error_message_i18n(self.message)
        self.message = localize(self.message_i18n, self.message)
        return self


class IdeaTaskResult(BaseModel):
    """一次写想法的任务（想法生成 / 假设探索）最后交了什么。"""

    ideas_written: int  # 这次任务写进课题的想法数
    dropped_as_duplicates: int  # 因为和已有想法（或同批里更早的候选）重复而没写的数


def _idea_task_result(kind: str, checkpoint: dict[str, Any]) -> IdeaTaskResult | None:
    """从任务自己的账本里读出「写了几个、因重复丢了几个」。

    写想法那一步没跑过（账本不在）一律 None——0 只表示「跑了，一个也没写」。

    - idea_forge：入库步骤记下的 ``forge_inserted_ids``；丢弃数是去重步骤在
      ``forge_candidates`` 上标了 ``duplicate`` 的候选（和已有想法重复，或和同批里
      排在前面的候选重复）。
    - discovery：``discovery.ideas`` 是按假设节点记的账，一个节点要么写成了想法、
      要么判成与这次探索之外的想法重复。关了 emit_ideas 的探索没有这本账。
    """
    if kind == "idea_forge":
        inserted = checkpoint.get("forge_inserted_ids")
        if not isinstance(inserted, list):
            return None
        candidates = checkpoint.get("forge_candidates")
        dropped = sum(
            1
            for c in (candidates if isinstance(candidates, list) else [])
            if isinstance(c, dict) and c.get("duplicate")
        )
        return IdeaTaskResult(ideas_written=len(inserted), dropped_as_duplicates=dropped)
    if kind == "discovery":
        state = checkpoint.get("discovery")
        ledger = state.get("ideas") if isinstance(state, dict) else None
        if not isinstance(ledger, dict):
            return None
        entries = [e for e in ledger.values() if isinstance(e, dict)]
        dropped = sum(1 for e in entries if e.get("duplicate"))
        written = sum(1 for e in entries if not e.get("duplicate") and e.get("idea_id"))
        return IdeaTaskResult(ideas_written=written, dropped_as_duplicates=dropped)
    return None


class VoyageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    mode: str = "loop"  # pipeline | template | loop（docs/task-system.md §7）
    goal: str
    status: str
    plan_iteration: int = 0  # 计划调整次数
    plan: list[Any] | None
    cursor: int
    budget: dict[str, Any] | None
    usage: dict[str, Any] | None
    project_id: uuid.UUID | None = None
    library_id: uuid.UUID | None = None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    # 仅 status == paused_error 时非空：这次为什么停下来
    last_error: VoyageErrorRead | None = None
    # 因临时性故障停住时，引擎会自己再试（停下后第 1、5、20 分钟各一次）。
    # retry_at：下一次自动重试的时刻；没排（不是临时性故障 / 三次用完 / 不在
    # paused_error）为 null。界面据此显示「N 分钟后自动重试」。
    retry_at: datetime | None = None
    # 已经排到第几次自动重试（1..3；0 = 没有自动重试过）。retry_at 非空时它就是
    # 即将进行的那一次；retry_at 为空且等于 3 说明自动重试已用完，要人来处理。
    retry_attempt: int = 0
    # 仅写想法的任务（idea_forge / discovery）且 status == done 时非空：写了几个想法、
    # 因重复丢了几个。界面不用再拿任务前后的想法列表去比。
    result: IdeaTaskResult | None = None
    # 任务的名字（core/texts.py）：{code: "task.<kind>[.变体]", params: {subject?, date?}}；
    # goal 本身不改写（是引擎写的中文原文）
    goal_i18n: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _label(self) -> "VoyageRead":
        self.goal_i18n = task_label(self.kind, self.goal)
        return self

    @model_validator(mode="wrap")
    @classmethod
    def _fill_from_checkpoint(cls, data: Any, handler: Any) -> "VoyageRead":
        """从 ORM 行构建时，把 checkpoint 里给界面看的那几项摘出来。

        checkpoint 整体不外露（体积大、是引擎内部工作区），所以不做成字段，只在这里取。
        """
        obj: VoyageRead = handler(data)
        if isinstance(data, dict | BaseModel):
            return obj
        checkpoint = getattr(data, "checkpoint", None)
        if isinstance(checkpoint, dict):
            obj._apply_checkpoint(checkpoint)
        return obj

    def _apply_checkpoint(self, checkpoint: dict[str, Any]) -> None:
        from app.agents.voyage.failures import auto_retry_attempt, auto_retry_due_at
        from app.models.voyage import TERMINAL_STATUSES

        if self.status not in TERMINAL_STATUSES:
            self.retry_attempt = auto_retry_attempt(checkpoint)
        if self.status == "done":
            self.result = _idea_task_result(self.kind, checkpoint)
        if self.status != "paused_error":
            return
        self.retry_at = auto_retry_due_at(checkpoint)
        raw = checkpoint.get("last_error")
        if isinstance(raw, dict) and raw.get("code") and raw.get("message"):
            try:
                self.last_error = VoyageErrorRead.model_validate(raw)
            except ValueError:  # 存量或手改过的脏数据：宁可不显示，也别让整个接口 500
                self.last_error = None


class VoyagePlanEvent(BaseModel):
    """一次计划调整的留痕（checkpoint["plan_history"]，engine 记录）。"""

    iteration: int  # 调整后的 plan_iteration
    source: str  # signal（执行结果规则分支）| navigator（AI 调整）| template（模板分支）
    reason: str  # 调整原因（大白话）
    added: int = 0  # 新增步骤数
    obsoleted: int = 0  # 作废步骤数
    trigger_step: str | None = None  # 触发调整的步骤标题
    at: datetime | None = None


class VoyageMessageCreate(BaseModel):
    """用户向任务发一条建议（非阻塞：agent 在下一个决策点参考）。"""

    text: str = Field(min_length=1, max_length=8000)


class VoyageMessageRead(BaseModel):
    """任务对话流的一条消息（用户建议 / agent 提问 / 回答 / agent 播报）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    seq: int  # 流内定序
    role: Literal["user", "agent"]
    kind: Literal["chat", "ask", "answer", "info"]
    author_id: uuid.UUID | None = None
    text: str
    # kind=ask: {ask_kind, diagnosis?, context?, options: [...]}；kind=answer: {choice?, extra?}
    payload: dict[str, Any] | None = None
    # 仅 kind=ask：open | answered | consumed | superseded（其余恒 none）
    status: str = "none"
    reply_to: uuid.UUID | None = None
    step_id: uuid.UUID | None = None
    consumed_at: datetime | None = None  # 仅 kind=chat：被 agent 消费的时间
    created_at: datetime

    @model_validator(mode="after")
    def _localize(self) -> "VoyageMessageRead":
        # 引擎写的消息在 payload.i18n 里带 code + 参数：按请求语言渲染 text
        if self.role == "agent":
            self.text = localized_message_text(self.text, self.payload)
        return self


class VoyageAskAnswer(BaseModel):
    """用户对 agent 提问的回答：自由文本 + 可选的快捷选项。

    - ``choice``：提问 options 里的候选 id（retry/replan/abort/…），引擎按它走
      确定性分支；不选也行，纯文本回答默认按「继续（附指示）」处理。
    - ``payload``：选项附加参数（如追加预算 {"add_tokens": 100000}）。
    """

    text: str = Field(default="", max_length=8000)
    choice: str | None = Field(default=None, max_length=32)
    payload: dict[str, Any] | None = None


class VoyageTerminalLogRead(BaseModel):
    """任务终端历史日志的一条：结构化日志行（event=log）或大模型完整输出（event=llm）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int  # 自增即时间序，前端据此排序 / 去重
    event: Literal["log", "llm"]
    level: str | None = None  # log 上色 level（info/step/success/error/plan/budget/gate）
    stage: str | None = None  # llm 环节（navigator/librarian/...）
    message: str
    at: datetime


class VoyageDetailRead(VoyageRead):
    steps: list[VoyageStepRead]
    # 计划调整历史（路由从 checkpoint["plan_history"] 填充；无调整为 []）
    plan_history: list[VoyagePlanEvent] = Field(default_factory=list)
    # 当前等回答的提问（paused_ask 时非空；路由填充）
    open_ask: VoyageMessageRead | None = None
