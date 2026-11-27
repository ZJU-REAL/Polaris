"""Navigator（领航 · planning）：把目标分解为步骤列表；执行失败时依据诊断重规划。

- 输出严格 JSON（{"steps": [...]}），做 schema 校验，解析失败重试 2 次；
- ``demo`` kind 用固定三步计划（不依赖 LLM 规划质量）；显式传
  ``params.confirm_budget=True`` 时第 2 步声明 ``requires_gate="compute_budget"``
  以演示人在环闸门（与 experiment 同款 opt-in，#626/#734）。
"""

import json
from collections.abc import Callable
from typing import Any

from app.agents.voyage.actions import known_actions
from app.agents.voyage.checks import validate_checks
from app.agents.voyage.guidance import workflows as guidance_workflows
from app.agents.voyage.plan_edit import experiment_round_nodes, validate_plan_edit
from app.core.llm.base import Message
from app.core.llm.router import LLMRouter
from app.models.voyage import VoyageRun
from app.services.process_packs import load_pack, plan_from_pack

_MAX_ATTEMPTS = 3  # 首次 + 重试 2 次

# 产出文本、走遗留 LLM/内容判定的基础动作（其余动作缺省补 no_error 机械验收）
_CONTENT_ACTIONS = frozenset({"llm.complete", "sleep", "artifact.write"})

PLAN_SYSTEM_PROMPT = """\
你是 Navigator，负责把科研目标分解为可执行的步骤计划。
只输出一个 JSON 对象，不要输出任何其他文字或 Markdown 代码块，格式：
{"steps": [{"title": "步骤标题", "action": "动作名", "params": {}, \
"acceptance": "验收标准", "requires_gate": null}]}
约束：
- action 只能取：%(actions)s
- llm.complete 的 params 需含 stage 与 prompt（prompt 可用 {goal} 模板变量）
- artifact.write 的 params 需含 name 与 content
- 需要人工审批的步骤把 requires_gate 设为闸门类型（如 "compute_budget"），否则为 null
- 步骤控制在 5 个以内
"""

REPLAN_SYSTEM_PROMPT = """\
你是 Navigator，负责在某个步骤验证失败后重新规划剩余步骤。
只输出一个 JSON 对象，不要输出任何其他文字或 Markdown 代码块，格式：
{"steps": [{"title": "步骤标题", "action": "动作名", "params": {}, \
"acceptance": "验收标准", "requires_gate": null}]}
约束与初次规划相同；action 只能取：%(actions)s。
输出的 steps 将替换原计划中失败步骤起的剩余部分。
"""

PLAN_EDIT_SYSTEM_PROMPT = """\
POLARIS_PLAN_EDIT
你是 Navigator，负责在某个步骤失败后对任务计划做增量编辑（docs/voyage-loop.md §5.3）。
只输出一个 JSON 对象，不要输出任何其他文字或 Markdown 代码块，两种形式二选一：
1. 编辑计划：{"reason": "一句话说明", "edits": [
   {"op": "add_nodes", "insert_after": "步骤id 或 null（null=插到失败位置）",
    "nodes": [{"title": "...", "action": "动作名", "params": {}, "acceptance": "验收标准",
    "requires_gate": null}]},
   {"op": "update_node", "step_id": "...", "params": {}},
   {"op": "obsolete_nodes", "step_ids": ["..."], "reason": "..."}]}
2. 建议收束：{"finish": true, "reason": "..."}
约束：
- action 只能取：%(actions)s
- 每个新节点必须带 acceptance；单次编辑新增节点 ≤ 8 个
- 只能引用未完成的步骤 id；已通过/已作废的步骤不可编辑
- 失败步骤会在编辑生效后自动作废，你只需给出替代/补充步骤
- artifact.write 只是把文本记录成平台产物（报告/笔记），llm.complete 只产出一段文本
  （分析/草拟）——这两个动作**不会执行任何命令、不接触执行环境或远端文件**；克隆仓库、
  装依赖、跑脚本这类要真实执行的事，必须用对应的领域动作步骤（把诊断与要求写进该步
  params，例如失败的是 experiment.setup 就新增一个 experiment.setup 节点）
"""


class NavigatorError(Exception):
    """规划失败（LLM 连续产出非法 JSON 等）。"""


# 固定计划模板的 kind（不靠 LLM 自由规划）
WIKI_KINDS = ("wiki_bootstrap", "wiki_ingest")
IDEA_KINDS = ("idea_forge", "idea_review", "idea_proposal")


# ---------------------------------------------------------------------------
# 计划模板注册表（#743，对齐 actions._REGISTRY / runners.registry 的形状）
#
# kind → 计划模板函数。原来是 Navigator.plan 里的一串 if 分支：每加一种任务
# 都要改分派处，模板与分派耦合在方法体里。改成注册表后模板在定义处自挂载，
# 分派只查表——这也是市场 workflow kind 插件的挂载缝：外部插件包 import 时
# 调 register_plan(kind) 即可接入固定计划，无需碰 Navigator（与 #736 给 LLM
# stage 留的插件命名空间缝同款远景）。
#
# 注意：未注册的 kind 不是错误——自由目标任务落到
# Navigator.plan 的 LLM 自由规划兜底路径（既有对外行为）。需要「必须有模板」
# 语义的调用方走 get_plan_builder（未注册抛 UnknownPlanKindError，可诊断）。
# ---------------------------------------------------------------------------

# 计划模板：run → 步骤列表；确定性重规划：(run, failed_step, diagnosis) → 步骤列表
PlanBuilder = Callable[[VoyageRun], list[dict[str, Any]]]
ReplanBuilder = Callable[[VoyageRun, dict[str, Any], str], list[dict[str, Any]]]

_PLAN_BUILDERS: dict[str, PlanBuilder] = {}
_REPLAN_BUILDERS: dict[str, ReplanBuilder] = {}


class UnknownPlanKindError(ValueError):
    """严格查找时 kind 没有注册的计划模板（拼错/插件未安装）。"""

    def __init__(self, kind: str, known: list[str]) -> None:
        self.kind = kind
        self.known = known
        super().__init__(f"no plan builder for kind {kind!r}; known kinds: {', '.join(known)}")


def _register(table: dict[str, Any], slot: str, kind: str, func: Any) -> None:
    key = kind.strip()
    if not key:
        raise ValueError(f"{slot} kind must be non-empty")
    # 重名直接拒绝——静默覆盖会把分派变成 import 顺序问题（同 runners.registry）
    if key in table:
        raise ValueError(f"{slot} already registered for kind: {key!r}")
    table[key] = func


def register_plan(kind: str) -> Callable[[PlanBuilder], PlanBuilder]:
    """把固定计划模板挂到 kind 上（可叠放：一个模板服务多个 kind，如 wiki_*）。"""

    def decorator(func: PlanBuilder) -> PlanBuilder:
        _register(_PLAN_BUILDERS, "plan builder", kind, func)
        return func

    return decorator


def register_replan(kind: str) -> Callable[[ReplanBuilder], ReplanBuilder]:
    """把确定性重规划（不经 LLM）挂到 kind 上；未挂的 kind 走 LLM 重规划。"""

    def decorator(func: ReplanBuilder) -> ReplanBuilder:
        _register(_REPLAN_BUILDERS, "replan builder", kind, func)
        return func

    return decorator


def known_plan_kinds() -> frozenset[str]:
    """已注册固定计划模板的 kind 全集。"""
    return frozenset(_PLAN_BUILDERS)


def get_plan_builder(kind: str) -> PlanBuilder:
    """严格查找：未注册抛 UnknownPlanKindError（带全量清单，可诊断）。

    Navigator.plan 自身不用严格查找——未注册 kind 落 LLM 兜底是既有行为；
    这个入口留给「必须有固定模板」的调用方（如未来 workflow kind 插件校验）。
    """
    builder = _PLAN_BUILDERS.get(kind)
    if builder is None:
        raise UnknownPlanKindError(kind, sorted(_PLAN_BUILDERS))
    return builder


@register_plan("wiki_bootstrap")
@register_plan("wiki_ingest")
def wiki_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """文献收集计划：每种模式只跑自己需要的步骤（docs/task-system.md §7（原 api-m2.md §7））。

    三种来源按 ``checkpoint.params.mode`` 分叉，共用后续步骤；简报与趋势必须成功后才
    提交水位线。``digest_only`` 用于今日已有论文更新时跳过抓取，直接重建简报与趋势。

    - ``search``：按查询词走 arXiv 检索 API；
    - ``snowball``：从锚点论文出发走引用/参考；
    - ``incremental``：从每日论文池按方向挑，不访问 arXiv。
    """
    params = (run.checkpoint or {}).get("params") or {}
    if params.get("digest_only") is True:
        steps = [
            ("生成每日简报", "wiki.daily_digest", "今日简报已基于今日更新论文生成"),
            ("综合滚动趋势", "wiki.trend_synthesize", "滚动趋势快照已更新"),
        ]
        return [
            {
                "title": title,
                "action": action,
                "params": {},
                "acceptance": acceptance,
                "checks": [{"kind": "no_error"}],
                "requires_gate": None,
            }
            for title, action, acceptance in steps
        ]

    if params.get("compile_only") is True:
        # 补写解读：只给点名的那几篇（checkpoint.params.paper_ids）写解读，再补概念和
        # 索引。不检索、不打分、不动同步进度
        steps = [
            ("补写没写成的解读", "wiki.compile", "点名的论文已生成解读"),
            ("概念上链 + embedding", "wiki.link_concepts", "双链概念已 upsert 并关联论文"),
        ]
        return [
            {
                "title": title,
                "action": action,
                "params": {},
                "acceptance": acceptance,
                "checks": [{"kind": "no_error"}],
                "requires_gate": None,
            }
            for title, action, acceptance in steps
        ]

    mode = params.get("mode") or ("incremental" if run.kind == "wiki_ingest" else "search")
    if mode == "bootstrap":  # 存量任务的旧名
        mode = "search"

    if mode == "snowball":
        first = ("从锚点论文扩展（Semantic Scholar）", "wiki.snowball", "引用/参考已扩展")
    elif mode == "incremental":
        first = ("从每日论文池筛选候选", "wiki.search_candidates", "候选论文已入库")
    else:
        first = ("按查询词检索 arXiv", "wiki.search_candidates", "候选论文已入库")

    steps = [
        first,
        ("相关性打分（LLM）", "wiki.score_relevance", "候选论文已全部打分或排除"),
        # 每篇论文各自走「取全文 → 写解读 → 建索引」，快的不等慢的 PDF（以前是
        # wiki.fetch_extract、wiki.compile 两步，存量计划里还有）
        (
            "获取全文并写解读",
            "wiki.fetch_compile",
            "top-N 论文已取全文（失败降级摘要）并生成解读",
        ),
        ("概念上链 + embedding", "wiki.link_concepts", "双链概念已 upsert 并关联论文"),
        ("生成每日简报", "wiki.daily_digest", "本次简报已持久化且覆盖保留/排除论文"),
        ("综合滚动趋势", "wiki.trend_synthesize", "滚动趋势快照已更新"),
        ("记录同步进度", "wiki.update_watermark", "文献库同步状态已更新"),
    ]
    if params.get("strategy") == "survey" and mode == "search":
        # 调研检索：按相关度查多个来源；第一遍筛完再沿引用关系找一批并补筛
        steps[0] = ("按相关度检索各文献来源", "wiki.search_candidates", "候选论文已入库")
        steps.insert(
            2,
            (
                "沿引用关系扩展并筛选",
                "wiki.expand_citations",
                "最相关论文的参考文献与施引文献已筛选",
            ),
        )
    if params.get("skip_digest") is True:
        # 「研究」的文献检索：后面找假设不读简报和趋势，这两步不跑（之后想看可以在
        # 文献库里单独生成今日简报）
        steps = [
            step for step in steps if step[1] not in ("wiki.daily_digest", "wiki.trend_synthesize")
        ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
        }
        for title, action, acceptance in steps
    ]


@register_plan("daily_feed_sync")
def daily_feed_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """每日新论文抓取固定四步计划（app/agents/voyage/actions_daily.py）。"""
    steps = [
        ("抓取订阅分类的新论文", "daily.fetch", "订阅分类的当天新公告已抓到"),
        ("去重入池", "daily.upsert", "新论文已入池，多分类命中已合并"),
        ("清理过期推送", "daily.cleanup", "7 天外的推送与无人收藏的论文已清理"),
        ("建立语义向量", "daily.embed", "本次新论文已补上向量"),
        ("触发文献库同步", "daily.sync_libraries", "各文献库的同步任务已入队"),
    ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
        }
        for title, action, acceptance in steps
    ]


@register_plan("idea_forge")
def forge_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """idea_forge 固定七步计划（docs/task-system.md §7 信号升级）。"""
    steps = [
        ("读取知识库上下文", "forge.read_context", "compiled wiki 页与概念已汇总为上下文"),
        ("信号采集（组合空白/趋势/局限）", "forge.collect_signals", "启用的信号源已完成采集"),
        ("研究空白综合", "forge.gap_analysis", "已产出带信号来源的研究空白清单"),
        ("生成候选 idea（LLM）", "forge.generate", "已生成 num_ideas 个候选 idea"),
        ("四维打分（LLM 逐条）", "forge.score", "候选 idea 已获得四维评分与理由"),
        ("语义去重（embedding + rerank）", "forge.dedup", "重复候选已丢弃并记录"),
        ("入库候选池", "forge.persist", "存活候选已入库（status=candidate，depth=sketch）"),
    ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
        }
        for title, action, acceptance in steps
    ]


def _proposal_step(
    title: str,
    action: str,
    acceptance: str,
    *,
    requires_gate: str | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "action": action,
        "params": params or {},
        "acceptance": acceptance,
        "checks": [{"kind": "no_error"}],
        "requires_gate": requires_gate,
    }


def _proposal_body_steps() -> list[dict[str, Any]]:
    """阶段二/三固定骨架（docs/task-system.md §7（原 api-idea2.md §5/§6））。"""
    return [
        _proposal_step(
            "相关工作定位", "proposal.related_work", "覆盖全部 grounding 论文并给出差异对比"
        ),
        _proposal_step(
            "研究方案设计", "proposal.design", "按 research_type 模板完成设计且给出依据"
        ),
        _proposal_step(
            "实验与评估计划", "proposal.experiments", "含主指标、资源核对与最小验证实验"
        ),
        _proposal_step(
            "新颖性核查", "proposal.novelty_check", "库内+外部相似工作已逐条差异论证且判定 novel"
        ),
        _proposal_step("风险与备选方案", "proposal.risks", "至少 2 条风险且各配缓解/备选"),
        _proposal_step("汇编入库", "proposal.assemble", "Research Proposal 已入库为 idea"),
        _proposal_step(
            "评审与修订", "proposal.review_revise", "四维专职评审完成，终评分数与遗留问题已落库"
        ),
    ]


@register_plan("idea_proposal")
def proposal_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """idea_proposal 固定计划（docs/task-system.md §7（原 api-idea2.md））：
    目标构建 →（显式 confirm_goal=True 时 idea_goal 闸门 + 修订）→ 方案深耕 → 评审修订。
    """
    params = (run.checkpoint or {}).get("params") or {}
    knobs = params.get("knobs") if isinstance(params.get("knobs"), dict) else {}
    # 闸门默认不拦（#626）：只有显式把 confirm_goal 传成 True 才插入审批断点
    confirm_goal = knobs.get("confirm_goal", False)
    steps = [
        _proposal_step(
            "目标构建（文献探索）", "goal.explore", "goal 已通过结构校验（grounding/可检验目标）"
        )
    ]
    if confirm_goal:
        steps.append(
            _proposal_step(
                "目标确认（人工审批）",
                "goal.refine",
                "研究目标已确认（如有审批意见则已并入）",
                requires_gate="idea_goal",
            )
        )
    return steps + _proposal_body_steps()


# 确定性重规划的诊断前缀（proposal.novelty_check 产出）
_DIAG_NEEDS_DIFF = "NEEDS_DIFFERENTIATION"
_DIAG_DUPLICATE = "DUPLICATE"


@register_replan("idea_proposal")
def proposal_replan(
    run: VoyageRun, failed_step: dict[str, Any], diagnosis: str
) -> list[dict[str, Any]]:
    """idea_proposal 确定性重规划（不经 LLM，docs/task-system.md §7（原 api-idea2.md §5））：

    - DUPLICATE → 插入 goal.refine 调整方向，再从 design 起重跑（用户显式开了
      confirm_goal 才带 idea_pivot 闸门；默认不拦，按重合详情自动调整）；
    - NEEDS_DIFFERENTIATION → 从 design 起重跑（带诊断回炉设计）；
    - 其余失败 → 从失败步骤起原样重跑（失败步骤带上诊断）。
    """
    body = _proposal_body_steps()

    def tail_from(action: str, diag: str | None) -> list[dict[str, Any]]:
        index = next((i for i, s in enumerate(body) if s["action"] == action), 0)
        tail = [dict(s, params=dict(s["params"])) for s in body[index:]]
        if diag:
            tail[0]["params"]["diagnosis"] = diag[:2000]
        return tail

    if diagnosis.startswith(_DIAG_DUPLICATE):
        # 闸门与初始计划同一开关：显式 confirm_goal=True 才在方向调整前停下等人拍板，
        # 否则 goal.refine 直接按重合详情自动调整方向（#626：默认不拦截）
        params = (run.checkpoint or {}).get("params") or {}
        knobs = params.get("knobs") if isinstance(params.get("knobs"), dict) else {}
        gated = bool(knobs.get("confirm_goal", False))
        pivot = _proposal_step(
            "方向调整确认（人工审批）" if gated else "方向调整（自动）",
            "goal.refine",
            "研究方向已按人工意见调整并通过结构校验"
            if gated
            else "研究方向已按重合详情调整并通过结构校验",
            requires_gate="idea_pivot" if gated else None,
            params={"reason": "duplicate"},
        )
        return [pivot, *tail_from("proposal.design", f"方向已调整（原判定：{diagnosis[:500]}）")]
    if diagnosis.startswith(_DIAG_NEEDS_DIFF):
        return tail_from("proposal.design", diagnosis)

    failed_action = str(failed_step.get("action") or "")
    if failed_action == "goal.explore":
        steps = proposal_plan(run)
        steps[0]["params"] = dict(steps[0]["params"]) | {"diagnosis": diagnosis[:2000]}
        return steps
    if failed_action == "goal.refine":
        # 修订失败：保留闸门语义重跑该步（闸门已批准过，engine 会直接放行）
        retry = dict(failed_step, params=dict(failed_step.get("params") or {}))
        retry["params"]["diagnosis"] = diagnosis[:2000]
        return [retry, *_proposal_body_steps()]
    if any(s["action"] == failed_action for s in body):
        return tail_from(failed_action, diagnosis)
    return tail_from(body[0]["action"], diagnosis)


@register_plan("idea_review")
def review_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """idea_review（辩论锦标赛）启动计划（docs/task-system.md §7）：
    配对 → 汇总；中间的 N 场辩论由 review.pair 的 plan_signal 按对局数展开成
    N 个 review.match 节点插入两者之间（引擎可逐场查预算，超限走降级收尾）。
    """
    steps = [
        ("配对（Swiss：按 Elo 相邻配对）", "review.pair", "参与 idea 已配对并置 under_review"),
        ("锦标赛汇总", "review.summarize", "赛果已汇总并写入活动流"),
    ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
            # 汇总是廉价收尾：预算耗尽也放行，别让辩论白跑（docs/task-system.md §7）
            "wrapup": action == "review.summarize",
        }
        for title, action, acceptance in steps
    ]


def experiment_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """experiment 启动计划（docs/task-system.md §7（原 voyage-loop.md §7），mode=loop）：
    计划 →（显式 confirm_budget=True 时过 compute_budget 闸门）建环境 → 冒烟
    → 第 1 轮运行 → 第 1 轮分析。
    后续轮次由 experiment.analyze 的 plan_signal 走确定性分支表动态追加
    （improve/debug → 下一轮 run+analyze；终止 → figures+report 收尾）。

    失败语义按节点分派：plan/setup/analyze/figures/report 失败走 loop 回灌
    （原地重试 → AI 计划调整）；smoke 保留 on_failure="fail"——动作内部已有
    LLM 修复循环（只受时间预算约束），仍失败会转向用户提问，不自动重规划
    且 max_attempts=1 防引擎级重跑整个修复循环。
    """
    # 预算闸门默认不拦（#626）：创建实验时显式传 confirm_budget=True 才在建环境前
    # 停下等审批；机制（Gate 模型 + engine 断点）原样保留。
    # run 可为 None（失败语义单测直接调计划模板），当默认（不拦）处理
    checkpoint = (run.checkpoint if run is not None else None) or {}
    confirm_budget = bool((checkpoint.get("params") or {}).get("confirm_budget"))
    steps = [
        (
            "实验计划（LLM）",
            "experiment.plan",
            "plan JSON（含 primary_metric）已通过严格校验并写入 Experiment.plan",
            None,
        ),
        (
            "建环境（SSH + 代码生成）",
            "experiment.setup",
            "远端 workdir 就绪、代码文件已写入、venv 依赖安装成功",
            "compute_budget" if confirm_budget else None,
        ),
        ("冒烟测试", "experiment.smoke", "run.sh --smoke 退出码为 0", None),
    ]
    head = []
    for title, action, acceptance, gate in steps:
        node: dict[str, Any] = {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            # 冒烟测试用退出码机械判定（原 Sextant 硬编码逻辑，docs/task-system.md §7）
            "checks": [{"kind": "exit_code", "value": 0}]
            if action == "experiment.smoke"
            else [{"kind": "no_error"}],
            "requires_gate": gate,
        }
        if action == "experiment.smoke":
            node["on_failure"] = "fail"
            node["budget"] = {"max_attempts": 1}
        head.append(node)
    return head + experiment_round_nodes(1)


@register_plan("experiment")
def _experiment_plan_entry(run: VoyageRun) -> list[dict[str, Any]]:
    """experiment 的注册入口：流程包是本 builder 内的另一条计划来源（provider）。

    流程包一期（#678，设计报告 §8.3）：创建实验时显式选了 process_pack 才走
    「加载包 → 由 phases 生成计划」；不选包走 experiment_plan 模板原路径。
    两条来源同属 experiment 一个 kind，收进同一个入口，不再散在分派处（#743）。
    """
    pack_name = ((run.checkpoint or {}).get("params") or {}).get("process_pack")
    if pack_name:
        return plan_from_pack(load_pack(str(pack_name)), run)
    return experiment_plan(run)


# voyage 级完成标准（docs/task-system.md §7）：engine 在规划时写入 run.done_criteria。
# experiment 防"过早宣告完成"：迭代必须有明确终止判定、报告必须已生成
_DONE_CRITERIA_BY_KIND: dict[str, dict[str, Any]] = {
    # discovery：汇总产物（全部节点+状态+统计）必须已落 checkpoint——树长了一半
    # 没收尾不算完成；被剪分支也在产物里留痕（§8.2 防择优汇报）
    "discovery": {
        "checks": [{"kind": "artifact_exists", "key": "artifacts.discovery-summary.json"}]
    },
    "experiment": {
        "checks": [
            # 至少有一轮真的跑出了主指标。原来只查「停止原因」+「报告已生成」，
            # 于是每轮 exit 1、指标全空，只要写出报告就照样 done——实测 voyage
            # 6c5df454 三轮里两轮失败仍宣告完成，还产出了一份基于空数据的报告。
            # 「跑完了」不等于「有结果」，完成标准必须要求后者。
            {"kind": "min_count", "field": "iterate.primary_metric_runs", "value": 1},
            {"kind": "artifact_exists", "key": "iterate.stopped_reason"},
            {"kind": "artifact_exists", "key": "report_done"},
        ]
    },
}


def done_criteria_for_kind(kind: str) -> dict[str, Any] | None:
    return _DONE_CRITERIA_BY_KIND.get(kind)


_WRITING_SECTION_TITLES = {
    "abstract": "Abstract",
    "introduction": "Introduction",
    "method": "Method",
    "experimental_setup": "Experimental Setup",
    "results": "Results",
    "conclusion": "Conclusion",
}


@register_plan("paper_writing")
def writing_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """paper_writing 固定计划（docs/task-system.md §7（原 api-m5-b.md §5））：
    分节固定顺序撰写 →（中期编译）→ Related Work（候选集内选引）→ 终编译。
    固定管线不重规划：所有步骤 on_failure="fail"；终编译 ok 才算 done。
    """
    params = (run.checkpoint or {}).get("params") or {}
    sections = [s for s in params.get("sections") or [] if s in _WRITING_SECTION_TITLES]
    related = bool(params.get("related_work"))
    steps: list[dict[str, Any]] = [
        {
            "title": f"撰写 {_WRITING_SECTION_TITLES[s]}",
            "action": "writing.section",
            "params": {"section": s},
            "acceptance": f"{s} 节已通过静态校验并写入稿件文件",
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
            "on_failure": "fail",
        }
        for s in sections
    ]
    if related:
        steps.append(
            {
                "title": "中期编译",
                "action": "writing.compile",
                "params": {"phase": "mid"},
                "acceptance": "编译已执行并记录诊断（中期编译不阻塞）",
                "checks": [{"kind": "no_error"}],
                "requires_gate": None,
                "on_failure": "fail",
            }
        )
        steps.append(
            {
                "title": "撰写 Related Work（候选集内选引）",
                "action": "writing.related_work",
                "params": {},
                "acceptance": "related_work 节已通过静态校验并写入稿件文件",
                "checks": [{"kind": "no_error"}],
                "requires_gate": None,
                "on_failure": "fail",
            }
        )
    steps.append(
        {
            "title": "终编译",
            "action": "writing.compile",
            "params": {"phase": "final"},
            "acceptance": "全文编译 status=ok",
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
            "on_failure": "fail",
            # 终编译把已写的分节变成成稿 PDF：预算耗尽也放行（docs/task-system.md §7）
            "wrapup": True,
        }
    )
    return steps


@register_plan("presentation")
def presentation_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """presentation 固定四步计划（论文分享 PPT）：
    取材 → 大纲（LLM）→ 甲板内容（LLM）→ 版式渲染 + 规范/视觉反馈迭代。
    固定管线不重规划：所有步骤 on_failure="fail"。
    """
    steps = [
        ("读取论文材料与配图", "present.collect", "论文正文/配图目录已汇总进 checkpoint"),
        ("设计分享大纲（LLM）", "present.outline", "已产出章节大纲 JSON"),
        ("生成幻灯片内容（LLM）", "present.slides", "甲板 JSON 已通过结构校验"),
        ("渲染 PPT + 反馈迭代", "present.build", "pptx 已生成并通过规范校验（视觉反馈尽力而为）"),
    ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
            "on_failure": "fail",
        }
        for title, action, acceptance in steps
    ]


@register_plan("paper_review")
def paper_review_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """paper_review 固定六步计划（docs/task-system.md §7（原 api-m5-c.md §1））：
    引用核验 → 事实查错 → 渲染稿件 → 评审员评审(×3) → 汇总(meta-review) → guardrail 校验。
    固定管线不重规划：所有步骤 on_failure="fail"。
    """
    steps = [
        ("引用核验", "review.citation_check", "全部 \\cite 已完成三态核验并写入 session payload"),
        ("事实查错", "review.fact_check", "数字比对 / claim 抽查 / \\ref 检查结果已落库"),
        ("渲染稿件", "review.render", "编译 PDF 前 9 页已渲染为 PNG（失败降级纯文本）"),
        ("评审员评审（×3）", "review.referees", "三位评审员意见已过 guardrail 并发布为消息"),
        ("汇总（meta-review）", "review.meta_review", "聚合评分与 meta 总结已写入 payload"),
        ("guardrail 校验", "review.guardrail", "通过判定与稿件流转已完成"),
    ]
    return [
        {
            "title": title,
            "action": action,
            "params": {},
            "acceptance": acceptance,
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
            "on_failure": "fail",
        }
        for title, action, acceptance in steps
    ]


@register_plan("discovery")
def discovery_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """discovery 启动计划（#642，设计报告 §8.2，mode=loop）：**只有播种一步**。

    树搜索不预排线性清单：seed/expand 每轮结束后按树状态（best_open_node +
    checkpoint 轮次账本）给出 plan_signal，由 plan_edit.discovery_signal_edits
    确定性追加下一步（继续扩展 / 汇总收尾）——计划是树探索过程的「已走轨迹」，
    真源在 hypothesis_nodes。
    """
    return [
        {
            "title": "生成根假设",
            "action": "hypothesis.seed",
            "params": {},
            "acceptance": "根假设已入树（断点重放时复用已有根）",
            "checks": [{"kind": "no_error"}],
            "requires_gate": None,
        }
    ]


@register_plan("demo")
def demo_plan(run: VoyageRun) -> list[dict[str, Any]]:
    """demo 航程固定三步：分析目标 → 生成产物 → 总结。

    预算闸门默认不拦（#626 的漏网处，#734 补齐）：与 experiment_plan 同款，
    创建时显式传 params.confirm_budget=True 才在「生成产物」前停下等审批；
    机制（Gate 模型 + engine 断点）原样保留，闸门链路的测试靠 opt-in 演示。
    """
    checkpoint = (run.checkpoint if run is not None else None) or {}
    confirm_budget = bool((checkpoint.get("params") or {}).get("confirm_budget"))
    return [
        {
            "title": "分析目标",
            "action": "llm.complete",
            "params": {
                "stage": "navigator",
                "prompt": "请分析以下科研目标，列出关键问题与切入点：{goal}",
            },
            "acceptance": "输出包含对目标的分析要点",
            "requires_gate": None,
        },
        {
            "title": "生成产物",
            "action": "artifact.write",
            "params": {
                "name": "demo-report.md",
                "content": "# Demo 任务产物\n\n目标：{goal}\n\n（由演示任务生成）\n",
            },
            "acceptance": "产物已写入 checkpoint",
            "requires_gate": "compute_budget" if confirm_budget else None,
        },
        {
            "title": "总结",
            "action": "llm.complete",
            "params": {
                "stage": "navigator",
                "prompt": "请对围绕以下目标的本次任务做一个简短总结：{goal}",
            },
            "acceptance": "输出包含总结内容",
            "requires_gate": None,
        },
    ]


def _extract_json(content: str) -> Any:
    """截取首个 '{' 到末个 '}' 之间的内容解析（容忍代码块围栏/前后杂讯）。"""
    start = content.find("{")
    end = content.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found")
    return json.loads(content[start : end + 1])


def validate_steps(
    data: Any, *, allowed_actions: frozenset[str] | set[str] | None = None
) -> list[dict[str, Any]]:
    """校验 {"steps": [...]} schema，返回规范化步骤列表；非法则抛 ValueError。

    ``allowed_actions``：进一步收窄可用动作域（None = 整个注册表）。计划调整时
    必须按任务的动作族收窄——线上实测过 LLM 给实验任务插入 wiki/每日抓论文动作，
    步骤"通过"了但干的完全是别的领域的事，终端里满屏「cs.AI 抓到 N 篇」。
    """
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        raise ValueError('expected {"steps": [...]}')
    steps: list[dict[str, Any]] = []
    actions = known_actions()
    for i, raw in enumerate(data["steps"]):
        if not isinstance(raw, dict):
            raise ValueError(f"step {i} is not an object")
        title = raw.get("title")
        action = raw.get("action")
        params = raw.get("params") or {}
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"step {i} missing title")
        if action not in actions:
            raise ValueError(f"step {i} has unknown action: {action!r}")
        if allowed_actions is not None and action not in allowed_actions:
            raise ValueError(
                f"step {i} action {action!r} 不在本任务可用的动作域内，"
                f"只能使用：{', '.join(sorted(allowed_actions))}"
            )
        if not isinstance(params, dict):
            raise ValueError(f"step {i} params is not an object")
        requires_gate = raw.get("requires_gate")
        if requires_gate is not None and not isinstance(requires_gate, str):
            raise ValueError(f"step {i} requires_gate must be string or null")
        acceptance = raw.get("acceptance")
        if acceptance is not None and not isinstance(acceptance, str):
            raise ValueError(f"step {i} acceptance must be string or null")
        checks = raw.get("checks")
        if checks is not None:
            try:
                checks = validate_checks(checks)
            except ValueError as e:
                raise ValueError(f"step {i} checks invalid: {e}") from e
        elif action not in _CONTENT_ACTIONS:
            # 平台批处理动作（wiki./forge./… 前缀）默认机械验收：无 error 即通过
            # （等价于旧 Sextant 前缀白名单，docs/task-system.md §7（原 voyage-loop.md §6））
            checks = [{"kind": "no_error"}]
        steps.append(
            {
                "title": title.strip(),
                "action": action,
                "params": params,
                "acceptance": acceptance,
                "checks": checks,
                "requires_gate": requires_gate or None,
            }
        )
    if not steps:
        raise ValueError("plan has no steps")
    return steps


def _workflow_templates_prompt(workflows: list[dict[str, Any]]) -> str:
    """自由规划 system prompt 的流程模板附录（项目启用的 workflow 技能）。"""
    lines = ["\n可用的流程模板（项目启用的流程技能）："]
    for w in workflows:
        titles = " → ".join(str(s.get("title", "")) for s in w.get("steps") or [])
        lines.append(f"- {w.get('slug')}：{w.get('name')}（步骤：{titles}）")
    lines.append(
        '若某个模板与目标匹配，直接输出 {"use_workflow": "<slug>"}（不要再自拟 steps）；'
        "都不匹配才自行规划。"
    )
    return "\n".join(lines)


def _expand_workflow(slug: str, workflows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 slug 展开 workflow 技能的步骤模板；slug 未知或 steps 非法抛 ValueError。"""
    entry = next((w for w in workflows if w.get("slug") == slug), None)
    if entry is None:
        raise ValueError(f"unknown workflow: {slug!r}")
    return validate_steps({"steps": entry.get("steps") or []})


# 领域计划（experiment.* 等）调整时唯一放行的通用动作：无副作用、不产出"看似完成"
# 的内容。llm.complete/artifact.write 见 allowed_edit_actions 内注释。
_DOMAIN_SAFE_GENERIC_ACTIONS = frozenset({"sleep"})


def allowed_edit_actions(run: VoyageRun) -> frozenset[str]:
    """计划调整（replan/on_result）可用的动作域：现有计划的动作族 + 通用动作。

    动作族按前缀推导（experiment. / wiki. / …）：实验任务的调整只能继续用
    experiment.* 与通用动作，不能引入 wiki/daily 等其他领域的平台动作——
    那些动作各有自己的任务类型与作用域假设，跨域插入会拿着错误的
    checkpoint 干别的领域的事。计划无前缀信息（纯通用动作）时不设限。
    """
    prefixes: set[str] = set()
    for step in run.plan or []:
        if not isinstance(step, dict):
            continue
        action = str(step.get("action") or "")
        if "." in action:
            prefixes.add(action.split(".", 1)[0] + ".")
    registry = frozenset(known_actions())
    if not prefixes:
        return registry
    allowed = {a for a in registry if any(a.startswith(p) for p in prefixes)}
    # 领域计划只放行无副作用的通用动作（sleep）。内容型通用动作（llm.complete /
    # artifact.write）曾被 Navigator 拿来"修远端文件"/"顶替分析步骤"——既执行不了
    # 任何东西，还把完成标准（依赖领域动作产出的 iterate 指标）永久堵死；prompt 里
    # 写明语义拦不住（#363 上线后线上仍复发），改为结构性禁止。
    allowed |= _DOMAIN_SAFE_GENERIC_ACTIONS & registry
    return frozenset(allowed)


class Navigator:
    def __init__(self, llm: LLMRouter) -> None:
        self._llm = llm

    async def _ask_for_steps(
        self,
        run: VoyageRun,
        system: str,
        user_prompt: str,
        workflows: list[dict[str, Any]] | None = None,
        allowed_actions: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        last_error: Exception | None = None
        for _attempt in range(_MAX_ATTEMPTS):
            result = await self._llm.complete(
                "navigator",
                [
                    Message(role="system", content=system),
                    Message(role="user", content=user_prompt),
                ],
                user_id=run.created_by,
                project_id=run.project_id,
                library_id=run.library_id,
                voyage_id=run.id,
            )
            try:
                data = _extract_json(result.content)
                if workflows and isinstance(data, dict) and data.get("use_workflow"):
                    return _expand_workflow(str(data["use_workflow"]), workflows)
                return validate_steps(data, allowed_actions=allowed_actions)
            except (ValueError, json.JSONDecodeError) as e:
                last_error = e
        raise NavigatorError(f"navigator produced invalid plan: {last_error}")

    async def plan(self, run: VoyageRun, context: dict[str, Any] | None = None) -> list[dict]:
        """目标 → 步骤列表。注册了固定计划模板的 kind 查表分派，其余 kind 用 LLM 规划。"""
        builder = _PLAN_BUILDERS.get(run.kind)
        if builder is not None:
            return builder(run)
        # 未注册的 kind 落到 LLM 自由规划——这是既有兜底行为（skills v1 的 custom
        # 等自由目标任务靠它），不是 unknown 错误；严格语义见 get_plan_builder。
        system = PLAN_SYSTEM_PROMPT % {"actions": ", ".join(sorted(known_actions()))}
        workflows = guidance_workflows(run.checkpoint or {})
        if workflows:
            system += _workflow_templates_prompt(workflows)
        user_prompt = f"目标：{run.goal}"
        if context:
            user_prompt += f"\n上下文：{json.dumps(context, ensure_ascii=False, default=str)}"
        return await self._ask_for_steps(run, system, user_prompt, workflows=workflows)

    async def replan(
        self,
        run: VoyageRun,
        failed_step: dict[str, Any],
        diagnosis: str,
        user_guidance: str | None = None,
    ) -> list[dict[str, Any]]:
        """验证失败后重规划：返回替换「失败步骤起的剩余计划」的新步骤列表。

        注册了确定性重规划的 kind（idea_proposal：novelty 三档分支等）查表分派，
        不经 LLM；``user_guidance``：用户在任务对话流里的未消费建议（优先遵循）。
        """
        deterministic = _REPLAN_BUILDERS.get(run.kind)
        if deterministic is not None:
            return deterministic(run, failed_step, diagnosis)
        allowed = allowed_edit_actions(run)
        system = REPLAN_SYSTEM_PROMPT % {"actions": ", ".join(sorted(allowed))}
        user_prompt = (
            f"目标：{run.goal}\n"
            f"原计划：{json.dumps(run.plan or [], ensure_ascii=False, default=str)}\n"
            f"失败步骤：{json.dumps(failed_step, ensure_ascii=False, default=str)}\n"
            f"失败诊断：{diagnosis}"
        )
        if user_guidance:
            user_prompt += f"\n用户对这次调整的补充指示（务必优先遵循）：\n{user_guidance}"
        return await self._ask_for_steps(run, system, user_prompt, allowed_actions=allowed)

    async def on_result(
        self,
        run: VoyageRun,
        failed_step: dict[str, Any],
        diagnosis: str,
        plan_state: str,
        user_guidance: str | None = None,
    ) -> dict[str, Any]:
        """loop 模式失败回灌：LLM 产出**计划编辑**而非替换尾部（docs/task-system.md §7）。

        输出经 validate_plan_edit 严格校验（schema / 动作域（按任务动作族收窄）/
        新增节点上限 / 新节点必须带验收）；连续非法抛 NavigatorError。
        ``user_guidance``：用户在任务对话流里的未消费建议（优先遵循）。
        """
        allowed = allowed_edit_actions(run)
        system = PLAN_EDIT_SYSTEM_PROMPT % {"actions": ", ".join(sorted(allowed))}
        user_prompt = (
            f"目标：{run.goal}\n"
            f"当前计划状态：\n{plan_state}\n"
            f"失败步骤：{json.dumps(failed_step, ensure_ascii=False, default=str)}\n"
            f"失败诊断：{diagnosis}"
        )
        if user_guidance:
            user_prompt += f"\n用户对这次调整的补充指示（务必优先遵循）：\n{user_guidance}"
        last_error: Exception | None = None
        for _attempt in range(_MAX_ATTEMPTS):
            result = await self._llm.complete(
                "navigator",
                [
                    Message(role="system", content=system),
                    Message(role="user", content=user_prompt),
                ],
                user_id=run.created_by,
                project_id=run.project_id,
                library_id=run.library_id,
                voyage_id=run.id,
            )
            try:
                data = _extract_json(result.content)
                return validate_plan_edit(
                    data,
                    step_validator=lambda d: validate_steps(d, allowed_actions=allowed),
                )
            except (ValueError, json.JSONDecodeError) as e:
                last_error = e
        raise NavigatorError(f"navigator produced invalid plan edit: {last_error}")
