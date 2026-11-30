"""引擎写给人看的句子：稳定的 code + 参数，按界面语言渲染（#871）。

引擎在 worker 里跑，没有界面语言可言；它写下的句子（暂停提示、提问、验收理由……）
以前只有中文。契约：

- 存一句话的地方旁边放一份 ``i18n``：``{"code": "pause.retry_scheduled",
  "params": {"reason": {"code": "error.transient.LLM_OVERLOADED"}, "minutes": 1, ...}}``。
  参数是字符串 / 数字，或者嵌套的同形对象（按同一种语言渲染）。原来的 ``text`` 照存
  （中文），老客户端、老数据照旧能看。
- 读的时候（API 序列化、SSE 转发）按请求的语言（``lang`` 参数 / ``Accept-Language``，
  见 core/lang.py）把认得的 code 重新渲染一遍；认不得的、没有 code 的老数据原样返回。
- 界面也可以只认 code 自己出文案（``tr()``）：code 稳定，参数名稳定。

模型写的自由文本（诊断、理由、标题）不翻译，留在内容的语言里——它们只会作为参数出现。

英文模板里 ``{n:plural:paper:papers}`` 渲染成「1 paper」「3 papers」。
"""

from __future__ import annotations

import re
import string
from typing import Any

from app.core.lang import current_lang

# code → (中文, English)。中文必须和改造前引擎写的句子一字不差：老数据靠它认出来。
CATALOG: dict[str, tuple[str, str]] = {}


def _define(entries: dict[str, tuple[str, str]]) -> None:
    CATALOG.update(entries)


# ---- 失败：出错位置 + 原因（failures.error_record 的 message） ----

ERROR_WHERE: dict[str, tuple[str, str]] = {
    "planner": ("规划任务时出错", "Couldn’t plan the task"),
    "verifier": ("检查步骤结果时出错", "Couldn’t check a step’s result"),
    "action": ("执行步骤时出错", "A step failed"),
    "driver": ("任务运行时出错", "The task hit an error"),
    "reconcile": ("任务已暂停", "The task is paused"),
}
ERROR_REASONS: dict[str, tuple[str, str]] = {
    "NETWORK": ("网络连接失败", "Network connection failed"),
    "TIMEOUT": ("请求超时", "The request timed out"),
    "RATE_LIMITED": ("请求太频繁，被对方服务暂时限流", "Too many requests; the service is limiting them"),
    "UPSTREAM_UNAVAILABLE": ("对方服务暂时不可用", "The service is temporarily unavailable"),
    "DB_BUSY": ("本地数据库正忙", "The local database is busy"),
    "AUTH": (
        "对方服务拒绝了访问（密钥或登录状态有问题）",
        "The service refused access. Check the key.",
    ),
    "BAD_REQUEST": ("对方服务不接受这次请求", "The service rejected the request"),
    "NOT_CONFIGURED": ("还没有配置可用的模型", "No model provider is set up"),
    "REFUSAL": ("模型拒绝了这次请求", "The model declined the request"),
    "INVALID_OUTPUT": ("拿到的结果不符合要求", "The result wasn’t in the expected form"),
    "MISSING_PREREQUISITE": ("缺少运行所需的文件或组件", "A file or component it needs is missing"),
    "INTERNAL": ("程序内部出错", "Something went wrong inside Polaris"),
    "STEP_FAILED": ("这一步执行失败", "The step failed"),
    "CHECK_FAILED": ("这一步的结果没有通过检查", "The step’s result didn’t pass its checks"),
    "NEEDS_USER": ("需要你来决定下一步", "Needs your decision"),
    "NO_PROGRESS": ("多次自动恢复后仍然没有进展", "No progress after several automatic recoveries"),
    # 类型化的模型错误（core/llm/errors.py 的 user_message）
    "LLM_ERROR": ("模型调用失败，请稍后重试", "The model call failed. Try again later."),
    "LLM_NOT_CONFIGURED": ("还没有配置模型服务的密钥", "No key is set for the model provider"),
    "LLM_UNREACHABLE": (
        "无法连接模型服务，请稍后重试",
        "Couldn’t reach the model provider. Try again later.",
    ),
    "LLM_RATE_LIMITED": (
        "模型服务请求过于频繁，请稍后重试",
        "Too many requests to the model provider. Try again later.",
    ),
    "LLM_OVERLOADED": (
        "模型服务暂时繁忙，请稍后重试",
        "The model provider is busy. Try again later.",
    ),
    "LLM_AUTH": (
        "模型服务拒绝了请求，请在设置中检查密钥",
        "The model provider refused the request. Check the key in Settings.",
    ),
    "LLM_BAD_REQUEST": ("模型服务不接受这次请求", "The model provider rejected the request"),
    "LLM_TRUNCATED": ("模型的回答太长，没有写完", "The model’s answer was too long and got cut off"),
    "LLM_REFUSED": ("模型拒绝了这次请求", "The model declined the request"),
    "LLM_SCHEMA": ("模型的回答不符合要求的格式", "The model’s answer wasn’t in the expected format"),
}
# 异常自带、但错误码和别的共用的说法（code 认不出它，只能按原文认）
ERROR_EXTRA_REASONS: dict[str, tuple[str, str]] = {
    "sources_unreachable": ("文献来源都连不上", "Couldn’t reach any paper source"),
}
_define({f"error.where.{k}": v for k, v in ERROR_WHERE.items()})
_define({f"error.code.{k}": v for k, v in ERROR_REASONS.items()})
_define({f"error.reason.{k}": v for k, v in ERROR_EXTRA_REASONS.items()})
_define({"error.message": ("{where}：{reason}", "{where}: {reason}")})

# ---- 暂停提示（failures.pause_notice） ----

_define(
    {
        f"error.transient.{k}": v
        for k, v in {
            "LLM_OVERLOADED": ("模型服务暂时繁忙", "The model provider is busy"),
            "LLM_RATE_LIMITED": (
                "模型服务请求太频繁，被暂时限流",
                "The model provider is limiting requests",
            ),
            "LLM_UNREACHABLE": ("暂时连不上模型服务", "Can’t reach the model provider"),
            "NETWORK": ("网络连接失败", "Network connection failed"),
            "TIMEOUT": ("请求超时", "The request timed out"),
            "RATE_LIMITED": (
                "请求太频繁，被对方服务暂时限流",
                "Too many requests; the service is limiting them",
            ),
            "UPSTREAM_UNAVAILABLE": ("对方服务暂时不可用", "The service is temporarily unavailable"),
            "DB_BUSY": ("本地数据库正忙", "The local database is busy"),
        }.items()
    }
)
_define(
    {
        f"error.model.{k}": v
        for k, v in {
            "NETWORK": ("暂时连不上模型服务", "Can’t reach the model provider"),
            "TIMEOUT": ("模型服务响应超时", "The model provider timed out"),
            "RATE_LIMITED": (
                "模型服务请求太频繁，被暂时限流",
                "The model provider is limiting requests",
            ),
            "UPSTREAM_UNAVAILABLE": ("模型服务暂时繁忙", "The model provider is busy"),
        }.items()
    }
)
_define(
    {
        "pause.retry_scheduled": (
            "{reason}，约 {minutes} 分钟后自动重试（第 {attempt} 次，共 {total} 次）。",
            "{reason}. Retrying in about {minutes} min (attempt {attempt} of {total}).",
        ),
        "pause.retries_exhausted": (
            "{reason}，已自动重试 {attempt} 次仍未恢复，任务已暂停，可以稍后手动重试。",
            "{reason}. Still failing after {attempt:plural:retry:retries}, so the task is "
            "paused. Retry it later.",
        ),
        "pause.transient": (
            "{reason}，任务已暂停，可以稍后重试。",
            "{reason}. The task is paused. Retry it later.",
        ),
        "pause.stopped": ("{message}，任务已暂停。", "{message}. The task is paused."),
    }
)

# ---- 验收理由（checks.py / sextant.py 的 verdict.reason） ----

_define(
    {
        "verdict.checks_passed": ("确定性检查全部通过（{summary}）", "All checks passed"),
        "verdict.check_unknown": ("未知检查类型：{kind}", "Unknown check: {kind}"),
        "verdict.check_failed": ("[{kind}] {error}", "{error}"),
        "verdict.all_passed": ("全部检查通过（含 LLM 判定）", "All checks passed"),
        "verdict.step_ok": ("确定性步骤 {action} 执行成功", "The step ran successfully"),
        "verdict.no_output": ("步骤无产出（observation.content 为空）", "The step produced no output"),
        "verdict.default_pass": (
            "未声明验收标准，且步骤有产出，默认通过",
            "Passed: the step produced output and has no other checks",
        ),
        "verdict.judge_invalid": (
            "自动校验没有给出合法的判定：{error}",
            "The automatic check didn’t return a valid verdict: {error}",
        ),
        "check.no_error": ("步骤报错：{error}", "The step reported an error: {error}"),
        "check.exit_code_missing": (
            "observation 缺少 exit_code（期望 {expected}）",
            "No exit code was reported (expected {expected})",
        ),
        "check.exit_code": ("exit_code {actual} != 期望 {expected}", "Exit code {actual}, expected {expected}"),
        "check.artifact_missing": ("产物缺失：checkpoint 中 {key} 为空", "Missing output: {key} is empty"),
        "check.not_object": ("字段 {field} 不是对象（实际 {type}）", "{field} isn’t an object (got {type})"),
        "check.missing_keys": ("字段 {field} 缺少必需键：{missing}", "{field} is missing required keys: {missing}"),
        "check.metric_config": (
            "metric 检查配置非法（op={op} value={value}）",
            "The metric check is set up wrong (op={op}, value={value})",
        ),
        "check.metric_missing": (
            "指标 {name} 未在 observation.metrics 中给出（期望 {op} {target}）",
            "Metric {name} wasn’t reported (expected {op} {target})",
        ),
        "check.metric_not_number": ("指标 {name} 值 {value} 不是数字", "Metric {name} isn’t a number: {value}"),
        "check.metric_failed": (
            "指标 {name} = {value}，不满足 {op} {target}",
            "Metric {name} is {value}, expected {op} {target}",
        ),
        "check.count_missing": (
            "字段 {field} 缺失或不可计数（期望数量 ≥ {minimum}）",
            "{field} is missing or can’t be counted (expected at least {minimum})",
        ),
        "check.count_low": (
            "字段 {field} 数量 {count} < 最低要求 {minimum}",
            "{field} has {count}, fewer than the {minimum} required",
        ),
    }
)

# ---- 提问（engine._raise_ask 的 text） ----

_INSTRUCT_OR_GIVE_UP = "Add more specific instructions, or give up."
_define(
    {
        "ask.planning_failed": (
            "AI 没能为这个目标规划出有效的执行计划，请补充更具体的指示，或选择放弃",
            f"AI couldn’t plan steps for this goal. {_INSTRUCT_OR_GIVE_UP}",
        ),
        "ask.extend_failed": (
            "按你的指示扩展计划时 AI 未能给出有效方案，请补充更具体的指示，或选择放弃",
            f"AI couldn’t extend the plan from your instructions. {_INSTRUCT_OR_GIVE_UP}",
        ),
        "ask.extend_rejected": (
            "按你的指示扩展计划时编辑未通过校验，请补充更具体的指示，或选择放弃",
            f"The plan change from your instructions didn’t pass validation. {_INSTRUCT_OR_GIVE_UP}",
        ),
        "ask.budget": (
            "token 预算已用尽，而且还没有可以收尾的产出。追加预算继续，还是放弃？",
            "The usage budget is used up and there’s nothing to wrap up yet. "
            "Add budget to continue, or give up?",
        ),
        "ask.done_criteria": (
            "所有步骤已执行完，但完成标准还没达成：{reason}。接受当前结果为完成，还是继续补做？",
            "All steps ran, but the task isn’t done yet: {reason}. "
            "Accept the current result, or keep going?",
        ),
        "ask.fatal_step": (
            "步骤「{step}」失败了{attempts}：{reason}。怎么处理？",
            "“{step}” failed{attempts}: {reason}. What should happen next?",
        ),
        "ask.attempts_note": ("（已尝试 {n} 次）", " after {n:plural:try:tries}"),
        "ask.no_progress_edit": (
            "同一个问题连续 {n} 次计划调整仍未解决（问题：{diagnosis}）。需要你给出指示，或选择收尾/放弃",
            "The same problem remains after {n:plural:plan change:plan changes} ({diagnosis}). "
            "Give instructions, wrap up, or give up.",
        ),
        "ask.no_progress_replan": (
            "同一个问题连续 {n} 次重规划仍未解决（问题：{diagnosis}）。需要你给出指示，或选择收尾/放弃",
            "The same problem remains after {n:plural:plan change:plan changes} ({diagnosis}). "
            "Give instructions, wrap up, or give up.",
        ),
        "ask.replan_error": (
            "AI 调整计划时没能给出有效方案，请补充更具体的指示，或选择放弃",
            f"AI couldn’t find a way to adjust the plan. {_INSTRUCT_OR_GIVE_UP}",
        ),
        "ask.no_adjust": (
            "这一步失败后 AI 认为不必再调整计划（理由：{reason}）。按当前结果收尾，还是给出指示继续？",
            "After this step failed, AI saw no need to change the plan ({reason}). "
            "Wrap up with the current results, or continue with instructions?",
        ),
        "ask.plan_edit_rejected": (
            "AI 给出的计划调整未通过校验，请补充更具体的指示，或选择放弃",
            f"AI’s plan change didn’t pass validation. {_INSTRUCT_OR_GIVE_UP}",
        ),
        "ask.replan_failed": (
            "AI 重规划时没能给出有效方案，请补充更具体的指示，或选择放弃",
            f"AI couldn’t work out new steps. {_INSTRUCT_OR_GIVE_UP}",
        ),
    }
)

# ---- 对话流播报（engine._post_agent_message 的 text） ----

_define(
    {
        "info.guidance_for_step": (
            "已收到你的 {n} 条建议，执行「{step}」时一并参考",
            "Got {n:plural:suggestion:suggestions}; they’ll be used for “{step}”",
        ),
        "info.guidance_for_plan_edit": (
            "计划调整时参考了你的 {n} 条建议",
            "Used {n:plural:suggestion:suggestions} of yours to adjust the plan",
        ),
        "info.guidance_for_replan": (
            "重规划时参考了你的 {n} 条建议",
            "Used {n:plural:suggestion:suggestions} of yours to redo the remaining steps",
        ),
        "info.step_failed_paused": (
            "步骤「{step}」失败，任务已暂停：{diagnosis}",
            "“{step}” failed, so the task is paused: {diagnosis}",
        ),
    }
)

# ---- 调研的提示（research run 的 survey.notes） ----

_define(
    {
        "survey.note.no_results": (
            "本次所有数据源均返回 0 篇；请复查检索配置、源站状态和时间窗口。",
            "No source returned any papers. Check the search terms, the sources and the time range.",
        ),
        "survey.note.query_plan_failed": (
            "没能让模型写检索查询（{error}），这次只用了简报里的关键词。",
            "The model couldn’t write search queries ({error}), so only the brief’s keywords were used.",
        ),
        "survey.note.source_failed": (
            "数据源失败——{source}：{error}",
            "{source} failed: {error}",
        ),
        "survey.note.expand_failed": (
            "按引用关系扩展没有做成（{error}），这次只用了检索到的论文",
            "Couldn’t follow citations ({error}), so only the papers found by search are used",
        ),
    }
)

# ---- 步骤名（code = step.<动作名>；与前端 taskText.ts 的 STEP_LABELS 同一套说法） ----

STEP_LABELS: dict[str, tuple[str, str]] = {
    "wiki.search_candidates": ("检索论文", "Search for papers"),
    "wiki.search_candidates.daily": ("从每日新论文里挑选", "Pick from the daily papers"),
    "wiki.snowball": ("扩展参考文献", "Follow references"),
    "wiki.expand_citations": ("沿引用扩展", "Follow citations"),
    "wiki.score_relevance": ("筛选相关论文", "Screen for relevance"),
    "wiki.fetch_extract": ("获取全文", "Get full text"),
    "wiki.compile": ("写解读", "Write summaries"),
    "wiki.fetch_compile": ("获取全文并写解读", "Read and summarise papers"),
    "wiki.link_concepts": ("整理概念", "Link concepts"),
    "wiki.daily_digest": ("写文献简报", "Write the digest"),
    "wiki.trend_synthesize": ("总结近期趋势", "Summarise recent trends"),
    "wiki.update_watermark": ("记录同步时间", "Save sync time"),
    "daily.fetch": ("获取订阅分类的新论文", "Fetch new papers in your categories"),
    "daily.upsert": ("去掉重复的论文", "Remove duplicates"),
    "daily.cleanup": ("清理过期论文", "Clear expired papers"),
    "daily.embed": ("建立检索索引", "Build the search index"),
    "daily.sync_libraries": ("更新文献库", "Update libraries"),
    "forge.read_context": ("阅读文献库", "Read the library"),
    "forge.collect_signals": ("寻找线索", "Look for leads"),
    "forge.gap_analysis": ("归纳研究空白", "Identify research gaps"),
    "forge.generate": ("提出想法", "Propose ideas"),
    "forge.score": ("给想法打分", "Score the ideas"),
    "forge.dedup": ("去掉重复的想法", "Remove duplicate ideas"),
    "forge.persist": ("保存想法", "Save the ideas"),
    "proposal.goal": ("确定研究目标", "Set the research goal"),
    "goal.explore": ("确定研究目标", "Set the research goal"),
    "proposal.related_work": ("梳理相关工作", "Position against related work"),
    "proposal.design": ("设计研究方案", "Design the approach"),
    "proposal.experiments": ("制定实验与评估计划", "Plan experiments and evaluation"),
    "proposal.novelty_check": ("核查新颖性", "Check novelty"),
    "proposal.risks": ("列出风险与备选方案", "List risks and fallbacks"),
    "proposal.assemble": ("汇总成研究方案", "Assemble the proposal"),
    "proposal.review_revise": ("评审并修订", "Review and revise"),
    "review.pair": ("安排对比", "Pair up ideas"),
    "review.match": ("两两对比", "Comparison"),
    "review.match.round": ("第 {round} 场对比", "Debate {round}"),
    "review.summarize": ("汇总结果", "Sum up the results"),
    "experiment.plan": ("制定实验计划", "Plan the experiment"),
    "experiment.setup": ("搭建环境并生成代码", "Set up and write the code"),
    "experiment.smoke": ("试运行", "Trial run"),
    "experiment.run": ("运行", "Run"),
    "experiment.run.round": ("第 {round} 轮运行", "Round {round}: run"),
    "experiment.analyze": ("分析结果", "Analyse results"),
    "experiment.analyze.round": ("第 {round} 轮分析", "Round {round}: analysis"),
    "experiment.figures": ("生成图表", "Make figures"),
    "experiment.report": ("写实验报告", "Write the report"),
    "writing.section": ("撰写章节", "Write a section"),
    "writing.section.named": ("撰写 {section}", "Write {section}"),
    "writing.compile": ("编译稿件", "Compile the manuscript"),
    "writing.related_work": ("撰写相关工作", "Write related work"),
    "review.citation_check": ("核对引用", "Check citations"),
    "review.fact_check": ("核对事实与数字", "Check facts and numbers"),
    "review.render": ("渲染稿件", "Render the manuscript"),
    "review.referees": ("三位评审员评审", "Review by three referees"),
    "review.meta_review": ("汇总评审意见", "Sum up the reviews"),
    "review.guardrail": ("给出结论", "Give the verdict"),
    "present.collect": ("读取论文和配图", "Read the paper and figures"),
    "present.outline": ("设计大纲", "Outline the talk"),
    "present.slides": ("写幻灯片内容", "Write the slides"),
    "present.build": ("生成幻灯片文件", "Build the deck"),
    "hypothesis.seed": ("提出第一批假设", "Propose the first hypotheses"),
    "hypothesis.expand": ("扩展并核对假设", "Expand and check hypotheses"),
    "hypothesis.expand.round": (
        "第 {round} 轮：扩展并核对假设",
        "Round {round}: expand and check hypotheses",
    ),
    "hypothesis.prune": ("淘汰站不住的假设", "Drop hypotheses that don’t hold"),
    "discovery.summarize": ("汇总假设", "Sum up the hypotheses"),
    "discovery.write_ideas": ("把假设写成想法", "Write hypotheses up as ideas"),
}
_define({f"step.{k}": v for k, v in STEP_LABELS.items()})

# ---- 任务名（code = task.<kind>…；与前端 taskText.ts 的 taskTitle 同一套说法） ----

_define(
    {
        "task.idea_forge": ("生成想法", "Generate ideas"),
        "task.idea_review": ("想法对比", "Idea comparison"),
        "task.idea_review.rerun": ("想法对比（补做没完成的）", "Idea comparison (unfinished ones)"),
        "task.idea_proposal": ("写研究方案", "Write a research proposal"),
        "task.experiment": ("实验：{subject}", "Experiment: {subject}"),
        "task.paper_writing": ("起草稿件：{subject}", "Draft manuscript: {subject}"),
        "task.paper_review": ("稿件评审：{subject}", "Manuscript review: {subject}"),
        "task.presentation": ("制作汇报幻灯片：{subject}", "Make slides: {subject}"),
        "task.discovery": ("寻找假设：{subject}", "Look for hypotheses: {subject}"),
        "task.wiki.search": ("检索文献：{subject}", "Find papers: {subject}"),
        "task.wiki.snowball": ("扩展参考文献：{subject}", "Follow references: {subject}"),
        "task.wiki.incremental": ("更新文献库：{subject}", "Update library: {subject}"),
        "task.wiki.digest": ("写文献简报：{subject}", "Write the digest: {subject}"),
        "task.wiki.compile_only": ("补写解读：{subject}", "Write missing summaries: {subject}"),
        "task.daily_feed_sync": ("获取每日新论文（{date}）", "Fetch daily papers ({date})"),
    }
)


# ---- 检索结果的推荐理由（services/literature/hit_reasons.py） ----

_define(
    {
        "discovery.reason.relevance_high": ("与检索主题高度相关", "Closely matches the search topic"),
        "discovery.reason.relevance_some": ("与检索主题部分相关", "Partly matches the search topic"),
        "discovery.reason.relevance_low": (
            "与检索主题关系不大",
            "Only loosely related to the search topic",
        ),
        "discovery.reason.cited": ("被引 {count} 次", "Cited {count:plural:time:times}"),
        "discovery.reason.recent": ("{year} 年的新工作", "Recent work from {year}"),
        "discovery.reason.sources": ("{count} 个来源都检索到了", "Found in {count} sources"),
        "discovery.reason.bridge": ("连接了不同学科", "Connects different disciplines"),
    }
)

# ---- 添加论文：解析失败的原因（paper_import.ParseFailedError）、批量添加里单篇的结果 ----
#
# 中文与改造前 paper_import 里写死的句子一字不差（单篇添加接口的 PARSE_FAILED 详情不变）。

_define(
    {
        "import.bibtex_unreadable": (
            "bibtex 解析出错（{error}）",
            "Couldn’t read the BibTeX entry ({error})",
        ),
        "import.bibtex_empty": ("bibtex 里没有可识别的条目", "No BibTeX entry found"),
        "import.bibtex_no_title": ("bibtex 条目缺少 title", "The BibTeX entry has no title"),
        "import.arxiv_limited_not_found": (
            "arXiv 正在限流，OpenAlex 上也查不到 {id}",
            "arXiv is limiting requests and OpenAlex has no record of {id}",
        ),
        "import.arxiv_not_found": ("arxiv 上查不到编号 {id}", "arXiv has no paper {id}"),
        "import.doi_not_found": ("OpenAlex 上查不到 DOI {doi}", "OpenAlex has no record of DOI {doi}"),
        "import.pmid_invalid": (
            "PMID 必须是数字，例如 31452104（收到 {value}）",
            "A PMID is a number, such as 31452104 (got {value})",
        ),
        "import.pmid_lookup_failed": (
            "查询 PMID {pmid} 失败（{error}）",
            "Couldn’t look up PMID {pmid} ({error})",
        ),
        "import.pmid_not_found": ("OpenAlex 上查不到 PMID {pmid}", "OpenAlex has no record of PMID {pmid}"),
        "import.corpus_id_invalid": (
            "Corpus ID 必须是正整数，例如 13756489",
            "A Corpus ID is a positive number, such as 13756489",
        ),
        "import.corpus_id_lookup_failed": (
            "Semantic Scholar 上查不到 Corpus ID {corpus_id}（{error}）",
            "Couldn’t look up Corpus ID {corpus_id} on Semantic Scholar ({error})",
        ),
        "import.corpus_id_not_found": (
            "Semantic Scholar 上查不到 Corpus ID {corpus_id}",
            "Semantic Scholar has no paper with Corpus ID {corpus_id}",
        ),
        "import.title_not_found": (
            "按标题没有找到这篇论文，请提供 arXiv 编号、DOI 或 PMID",
            "No paper with this title was found. Give its arXiv ID, DOI or PMID.",
        ),
        "import.no_library": ("课题未关联可写入的文献库", "The topic has no library to add papers to"),
        "import.library_missing": ("这个文献库已经不在了", "This library no longer exists"),
    }
)


# ---- 渲染 ----


class _Formatter(string.Formatter):
    def __init__(self, lang: str) -> None:
        super().__init__()
        self.lang = lang

    def get_value(self, key: Any, args: Any, kwargs: Any) -> Any:
        return kwargs.get(key, "") if isinstance(key, str) else ""

    def format_field(self, value: Any, format_spec: str) -> str:
        if is_coded(value):
            # 嵌套参数可带 text：中文用它（原来那句里的原词，例如步骤的原标题）
            original = value.get("text")
            if self.lang != "en" and isinstance(original, str):
                value = original
            else:
                value = render(value, lang=self.lang) or (original or "")
        if format_spec.startswith("plural:"):
            _, one, many = (format_spec.split(":", 2) + ["", ""])[:3]
            try:
                count = int(value)
            except (TypeError, ValueError):
                return str(value)
            return f"{count} {one if count == 1 else many}"
        return format(value, format_spec) if format_spec else str(value)


def is_coded(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("code"), str)


def coded(code: str, **params: Any) -> dict[str, Any]:
    """``{"code", "params"}``：存进库 / 返回给界面的那一份。"""
    if code not in CATALOG:
        raise KeyError(f"unknown text code: {code}")
    return {"code": code, "params": params} if params else {"code": code}


def render(i18n: Any, *, lang: str | None = None) -> str | None:
    """按 ``lang``（缺省：当前请求的语言）渲染；认不出的 code 返回 None。"""
    if not is_coded(i18n):
        return None
    templates = CATALOG.get(i18n["code"])
    if templates is None:
        return None
    lang = lang or current_lang()
    template = templates[1] if lang == "en" else templates[0]
    params = i18n.get("params")
    try:
        return _Formatter(lang).format(template, **(params if isinstance(params, dict) else {}))
    except (ValueError, IndexError):
        return None


def say(code: str, **params: Any) -> tuple[str, dict[str, Any]]:
    """引擎写一句话：(中文原文, i18n)。中文照旧存进 text，i18n 存在它旁边。"""
    i18n = coded(code, **params)
    return render(i18n, lang="zh") or "", i18n


def localize(i18n: Any, fallback: str, *, lang: str | None = None) -> str:
    """读的时候：认得 code 就按语言重新渲染，否则原样返回存着的那句。

    中文请求不重新渲染：存着的就是中文原文，原样返回最稳。
    """
    lang = lang or current_lang()
    if lang != "en":
        return fallback
    return render(i18n, lang=lang) or fallback


# ---- 认出老数据：按中文原文反查 code ----

_ERROR_INDEX: dict[str, dict[str, Any]] | None = None


def _error_index() -> dict[str, dict[str, Any]]:
    global _ERROR_INDEX
    if _ERROR_INDEX is None:
        reasons = [f"error.code.{k}" for k in ERROR_REASONS] + [
            f"error.reason.{k}" for k in ERROR_EXTRA_REASONS
        ]
        index: dict[str, dict[str, Any]] = {}
        for reason in reasons:
            index.setdefault(CATALOG[reason][0], {"code": reason})
            for where in ERROR_WHERE:
                item = coded("error.message", where=coded(f"error.where.{where}"), reason=coded(reason))
                index.setdefault(render(item, lang="zh") or "", item)
        _ERROR_INDEX = index
    return _ERROR_INDEX


def error_message_i18n(message: str | None) -> dict[str, Any] | None:
    """一条失败说明（``last_error.message``、研究的 ``attention.detail``）对应的 i18n。

    这些句子是有限的「出错位置 × 原因」组合，按原文就认得出来，老数据也一样；
    异常自己写的说明（认不出）返回 None，原样显示。
    """
    return _error_index().get((message or "").strip())


_CHECKS_PASSED_RE = re.compile(r"^确定性检查全部通过（(.*)）$")


def verdict_i18n(verdict: Any) -> dict[str, Any] | None:
    """一条验收结论的 i18n：新写的带着；老数据认几种固定说法。"""
    if not isinstance(verdict, dict):
        return None
    if is_coded(verdict.get("i18n")):
        return verdict["i18n"]
    reason = str(verdict.get("reason") or "")
    if (m := _CHECKS_PASSED_RE.match(reason)) is not None:
        return coded("verdict.checks_passed", summary=m.group(1))
    return error_message_i18n(reason)


# ---- 步骤名 / 任务名：由动作名（任务类型）和原标题推出来，老数据一样适用 ----

_ROUND_RE = re.compile(r"第\s*(\d+)\s*(轮|场)")
_ROUND_ACTIONS = frozenset(
    {"experiment.run", "experiment.analyze", "review.match", "hypothesis.expand"}
)


def step_label(action: str, title: str) -> dict[str, Any] | None:
    """步骤的名字：``{"code": "step.<动作名>[.变体]", "params": {...}}``；动作不认得为 None。"""
    if action in _ROUND_ACTIONS and (m := _ROUND_RE.search(title or "")) is not None:
        return coded(f"step.{action}.round", round=int(m.group(1)))
    if action == "writing.section":
        section = (title or "").removeprefix("撰写").strip()
        if section:
            return coded("step.writing.section.named", section=section)
    if action == "wiki.search_candidates" and "每日论文池" in (title or ""):
        return coded("step.wiki.search_candidates.daily")
    if action in STEP_LABELS:
        return coded(f"step.{action}")
    return None


def _subject(goal: str) -> str:
    for sep in ("：", ":"):
        if sep in goal:
            return goal.split(sep, 1)[1].strip()
    return goal.strip()


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def task_label(kind: str, goal: str) -> dict[str, Any] | None:
    """任务的名字：``{"code": "task.<kind>[.变体]", "params": {"subject"?, "date"?}}``。"""
    goal = goal or ""
    subject = _subject(goal)
    if kind == "idea_forge":
        return coded("task.idea_forge")
    if kind == "idea_review":
        return coded("task.idea_review.rerun" if "补赛" in goal else "task.idea_review")
    if kind == "idea_proposal":
        return coded("task.idea_proposal")
    if kind in ("experiment", "paper_writing", "paper_review", "presentation", "discovery"):
        return coded(f"task.{kind}", subject=subject)
    if kind in ("wiki_bootstrap", "wiki_ingest"):
        if goal.startswith("补写解读"):
            return coded("task.wiki.compile_only", subject=subject)
        if "简报" in goal:
            return coded("task.wiki.digest", subject=subject)
        if goal.startswith("从锚点论文扩展"):
            return coded("task.wiki.snowball", subject=subject)
        if goal.startswith("每日自动同步"):
            return coded("task.wiki.incremental", subject=subject)
        return coded("task.wiki.search", subject=subject)
    if kind == "daily_feed_sync" and (m := _DATE_RE.search(goal)) is not None:
        return coded("task.daily_feed_sync", date=m.group(0))
    return None


# ---- 读的时候：API 序列化与 SSE 转发共用 ----
#
# 标题（step.title / voyage.goal）不改写：界面现在从中文原标题里认序号和变体（stepLabel /
# taskTitle），改成英文会让它认错。名字另给一份 label / goal_i18n。


def localized_message_text(text: str, payload: Any) -> str:
    """对话流消息的 text：payload.i18n 认得就按语言渲染。"""
    i18n = payload.get("i18n") if isinstance(payload, dict) else None
    return localize(i18n, text)


def localized_verdict(verdict: Any) -> Any:
    """验收结论：补上 i18n（老数据按原文认），reason 按语言渲染。"""
    if not isinstance(verdict, dict):
        return verdict
    i18n = verdict_i18n(verdict)
    if i18n is None:
        return verdict
    reason = localize(i18n, str(verdict.get("reason") or ""))
    return {**verdict, "i18n": i18n, "reason": reason}


def localized_error_message(message: str) -> str:
    return localize(error_message_i18n(message), message)


def localize_message_dict(message: Any) -> Any:
    """SSE 里的一条消息（voyage_messages.serialize_message 的形状）。"""
    if not isinstance(message, dict) or not isinstance(message.get("text"), str):
        return message
    return {**message, "text": localized_message_text(message["text"], message.get("payload"))}


def localize_step_dict(step: Any) -> Any:
    """SSE 里的一个步骤（engine._serialize_step 的形状）：加 label，结论按语言渲染。"""
    if not isinstance(step, dict):
        return step
    out = dict(step)
    out["label"] = step_label(str(step.get("action") or ""), str(step.get("title") or ""))
    if "verdict" in out:
        out["verdict"] = localized_verdict(out["verdict"])
    return out


def localize_event(event: str, data: Any) -> Any:
    """任务事件流里按请求语言改写的那几种事件；其余原样。"""
    if not isinstance(data, dict):
        return data
    if event in ("message", "ask.created") and "message" in data:
        return {**data, "message": localize_message_dict(data["message"])}
    if event == "step" and "step" in data:
        return {**data, "step": localize_step_dict(data["step"])}
    return data


__all__ = [
    "CATALOG",
    "coded",
    "error_message_i18n",
    "is_coded",
    "localize",
    "render",
    "say",
    "step_label",
    "task_label",
    "verdict_i18n",
]
