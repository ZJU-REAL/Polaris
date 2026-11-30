"""引擎写给人看的句子跟着界面语言走（#871）：code + 参数存着，读的时候按请求语言渲染。

- 中文原文和改造前一字不差（老客户端、老数据、引擎内部拿它当诊断都不受影响）；
- 英文请求（``Accept-Language: en`` / ``?lang=en``）拿到英文；
- 没记 code 的老数据原样返回，认得出的几种固定说法也能按语言渲染。
"""

import uuid

import httpx
import pytest

from app.agents.voyage import actions as actions_registry
from app.agents.voyage.checks import run_deterministic_checks
from app.agents.voyage.engine import VoyageEngine, _ask
from app.agents.voyage.failures import (
    AUTO_RETRY_DELAYS_MINUTES,
    MESSAGES,
    error_record,
    pause_notice,
    schedule_auto_retry,
)
from app.core.db import get_sessionmaker
from app.core.lang import use_lang
from app.core.llm import errors as llm_errors
from app.core.llm.router import LLMRouter
from app.core.texts import (
    CATALOG,
    ERROR_REASONS,
    localize_event,
    render,
    step_label,
    task_label,
)
from app.models.voyage import VoyageMessage, VoyageRun, VoyageStep
from app.schemas.voyage import VoyageMessageRead, VoyageStepRead
from tests.conftest import RecordingBus, register_and_login

EN = {"Accept-Language": "en-US,en;q=0.9"}


class _Flaky:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def __call__(self, ctx, params):
        raise self.exc


async def _project(client, email: str) -> tuple[str, dict]:
    token = await register_and_login(client, email)
    headers = {"Authorization": f"Bearer {token}"}
    resp = await client.post("/api/projects", json={"name": "texts"}, headers=headers)
    return resp.json()["id"], headers


async def _failing_run(client, monkeypatch, exc: Exception, email: str) -> tuple[uuid.UUID, dict]:
    monkeypatch.setitem(actions_registry._REGISTRY, "test.flaky", _Flaky(exc))  # noqa: SLF001
    project_id, headers = await _project(client, email)
    async with get_sessionmaker()() as session:
        run = VoyageRun(
            project_id=uuid.UUID(project_id),
            kind="wiki_ingest",
            mode="pipeline",
            goal="按查询词检索入库：图神经网络",
            status="planning",
            plan=[{"title": "会出错的一步", "action": "test.flaky", "params": {}}],
        )
        session.add(run)
        await session.commit()
        run_id = run.id
    await VoyageEngine(event_bus=RecordingBus(), llm_router=LLMRouter()).run(run_id)
    return run_id, headers


# ---- 中文原文不变 ----


def test_chinese_wording_is_unchanged():
    """MESSAGES 与类型化模型错误的说法都出自文案表，和以前一字不差。"""
    assert MESSAGES["INVALID_OUTPUT"] == "拿到的结果不符合要求"
    assert MESSAGES["DB_BUSY"] == "本地数据库正忙"
    for cls in vars(llm_errors).values():
        if isinstance(cls, type) and issubclass(cls, llm_errors.LLMError):
            assert ERROR_REASONS[cls.code][0] == cls.user_message, cls
    error = error_record("INVALID_OUTPUT", transient=False, source="action")
    assert pause_notice(error, {}) == "执行步骤时出错：拿到的结果不符合要求，任务已暂停。"
    transient = error_record("LLM_OVERLOADED", transient=True, source="action")
    checkpoint: dict = {}
    schedule_auto_retry(checkpoint, transient)
    assert pause_notice(transient, checkpoint) == (
        "模型服务暂时繁忙，约 1 分钟后自动重试（第 1 次，共 3 次）。"
    )
    checkpoint = {"auto_retry": {"attempt": len(AUTO_RETRY_DELAYS_MINUTES), "next_at": None}}
    assert pause_notice(transient, checkpoint) == (
        "模型服务暂时繁忙，已自动重试 3 次仍未恢复，任务已暂停，可以稍后手动重试。"
    )
    question = _ask("ask.planning_failed")["question"]
    assert question == "AI 没能为这个目标规划出有效的执行计划，请补充更具体的指示，或选择放弃"
    verdict, _ = run_deterministic_checks([{"kind": "no_error"}], observation={}, checkpoint={})
    assert verdict["reason"] == "确定性检查全部通过（no_error）"


def test_every_code_has_both_languages_and_renders():
    for code, (zh, en) in CATALOG.items():
        assert zh and en, code
        assert render({"code": code}, lang="en") is not None, code


def test_plural_and_nested_params():
    step = {**step_label("experiment.run", "第 2 轮运行"), "text": "第 2 轮运行"}
    text = render(
        {"code": "info.guidance_for_step", "params": {"n": 1, "step": step}}, lang="en"
    )
    assert text == "Got 1 suggestion; they’ll be used for “Round 2: run”"
    zh = render({"code": "info.guidance_for_step", "params": {"n": 3, "step": step}}, lang="zh")
    assert zh == "已收到你的 3 条建议，执行「第 2 轮运行」时一并参考"


# ---- 读的时候按请求语言渲染 ----


async def test_pause_notice_and_error_follow_the_request_language(client, queue_stub, monkeypatch):
    run_id, headers = await _failing_run(
        client, monkeypatch, ValueError("bad json"), "texts-permanent@example.com"
    )
    url = f"/api/voyages/{run_id}/messages"
    zh = [m for m in (await client.get(url, headers=headers)).json() if m["kind"] == "info"]
    english = {**headers, **EN}
    en = [m for m in (await client.get(url, headers=english)).json() if m["kind"] == "info"]
    assert zh[0]["text"] == "执行步骤时出错：拿到的结果不符合要求，任务已暂停。"
    assert en[0]["text"] == (
        "A step failed: The result wasn’t in the expected form. The task is paused."
    )
    i18n = en[0]["payload"]["i18n"]
    assert i18n["code"] == "pause.stopped"
    assert i18n["params"]["message"]["params"]["reason"] == {"code": "error.code.INVALID_OUTPUT"}

    detail = (await client.get(f"/api/voyages/{run_id}?lang=en", headers=headers)).json()
    assert detail["last_error"]["message"] == (
        "A step failed: The result wasn’t in the expected form"
    )
    assert detail["last_error"]["message_i18n"]["code"] == "error.message"
    assert detail["goal"] == "按查询词检索入库：图神经网络"  # 原文不改写
    assert detail["goal_i18n"] == {"code": "task.wiki.search", "params": {"subject": "图神经网络"}}
    detail_zh = (await client.get(f"/api/voyages/{run_id}", headers=headers)).json()
    assert detail_zh["last_error"]["message"] == "执行步骤时出错：拿到的结果不符合要求"


async def test_a_retry_notice_says_when_in_english(client, queue_stub, monkeypatch):
    run_id, headers = await _failing_run(
        client, monkeypatch, httpx.ConnectError("refused"), "texts-transient@example.com"
    )
    url = f"/api/voyages/{run_id}/messages?lang=en"
    infos = [m for m in (await client.get(url, headers=headers)).json() if m["kind"] == "info"]
    assert infos[0]["text"] == (
        "Network connection failed. Retrying in about 1 min (attempt 1 of 3)."
    )
    assert infos[0]["payload"]["i18n"]["code"] == "pause.retry_scheduled"
    assert infos[0]["payload"]["detail"]  # 原始报错照旧留在 payload 里


async def test_an_ask_is_asked_in_the_request_language(client, queue_stub):
    project_id, headers = await _project(client, "texts-ask@example.com")
    me = (await client.get("/api/users/me", headers=headers)).json()
    engine = VoyageEngine(event_bus=RecordingBus(), llm_router=LLMRouter())
    async with get_sessionmaker()() as session:
        run = VoyageRun(
            project_id=uuid.UUID(project_id),
            kind="demo",
            goal="随便一个目标",
            status="planning",
            created_by=uuid.UUID(me["id"]),
        )
        session.add(run)
        await session.commit()
        await engine._raise_ask(  # noqa: SLF001
            session,
            run,
            ask_kind="planning_failed",
            **_ask("ask.planning_failed"),
            options=[{"id": "abort", "zh": "放弃任务", "en": "Give up"}],
        )
        run_id = run.id
    detail = (await client.get(f"/api/voyages/{run_id}", headers={**headers, **EN})).json()
    assert detail["open_ask"]["text"] == (
        "AI couldn’t plan steps for this goal. Add more specific instructions, or give up."
    )
    assert detail["open_ask"]["payload"]["i18n"] == {"code": "ask.planning_failed"}
    zh = (await client.get(f"/api/voyages/{run_id}/messages", headers=headers)).json()
    assert zh[0]["text"].startswith("AI 没能为这个目标规划出有效的执行计划")


async def test_steps_carry_a_label_and_an_english_verdict(client, queue_stub):
    project_id, headers = await _project(client, "texts-steps@example.com")
    verdict, _ = run_deterministic_checks([{"kind": "no_error"}], observation={}, checkpoint={})
    async with get_sessionmaker()() as session:
        run = VoyageRun(
            project_id=uuid.UUID(project_id),
            kind="experiment",
            mode="pipeline",
            goal="实验验证：更稀疏的注意力",
            status="done",
            plan=[],
        )
        session.add(run)
        await session.flush()
        session.add_all(
            [
                VoyageStep(
                    run_id=run.id,
                    seq=0,
                    title="第 2 轮运行",
                    action="experiment.run",
                    status="passed",
                    verdict=verdict,
                ),
                # 老数据：结论里没有 i18n
                VoyageStep(
                    run_id=run.id,
                    seq=1,
                    title="实验报告（LLM）",
                    action="experiment.report",
                    status="passed",
                    verdict={"passed": True, "reason": "确定性检查全部通过（no_error）"},
                ),
                VoyageStep(
                    run_id=run.id,
                    seq=2,
                    title="模型自己起的步骤",
                    action="artifact.write",
                    status="passed",
                    verdict={"passed": True, "reason": "产出完整，覆盖了目标"},
                ),
            ]
        )
        await session.commit()
        run_id = run.id
    steps = (await client.get(f"/api/voyages/{run_id}", headers={**headers, **EN})).json()["steps"]
    assert [s["title"] for s in steps] == ["第 2 轮运行", "实验报告（LLM）", "模型自己起的步骤"]
    assert steps[0]["label"] == {"code": "step.experiment.run.round", "params": {"round": 2}}
    assert steps[1]["label"] == {"code": "step.experiment.report"}
    assert steps[2]["label"] is None
    assert [s["verdict"]["reason"] for s in steps] == [
        "All checks passed",
        "All checks passed",
        "产出完整，覆盖了目标",  # 模型写的理由不翻译
    ]
    assert steps[1]["verdict"]["i18n"]["code"] == "verdict.checks_passed"
    zh = (await client.get(f"/api/voyages/{run_id}", headers=headers)).json()["steps"]
    assert zh[1]["verdict"]["reason"] == "确定性检查全部通过（no_error）"


async def test_old_messages_without_a_code_are_returned_as_stored(client, queue_stub):
    project_id, headers = await _project(client, "texts-old@example.com")
    async with get_sessionmaker()() as session:
        run = VoyageRun(project_id=uuid.UUID(project_id), kind="demo", goal="g", status="done")
        session.add(run)
        await session.flush()
        session.add(
            VoyageMessage(run_id=run.id, seq=1, role="agent", kind="info", text="旧的一句播报")
        )
        await session.commit()
        run_id = run.id
    messages = (await client.get(f"/api/voyages/{run_id}/messages?lang=en", headers=headers)).json()
    assert [m["text"] for m in messages] == ["旧的一句播报"]


def test_sse_events_are_rendered_per_subscriber():
    data = {"message": {"text": "token 预算已用尽…", "payload": {"i18n": {"code": "ask.budget"}}}}
    with use_lang("en"):
        out = localize_event("ask.created", data)
        step = localize_event(
            "step",
            {"step": {"action": "wiki.fetch_compile", "title": "取全文", "verdict": None}},
        )
    assert out["message"]["text"].startswith("The usage budget is used up")
    assert step["step"]["label"] == {"code": "step.wiki.fetch_compile"}
    with use_lang("zh"):
        assert localize_event("ask.created", data) == data
    assert localize_event("log", {"message": "日志"}) == {"message": "日志"}


@pytest.mark.parametrize(
    ("kind", "goal", "code"),
    [
        ("idea_forge", "Idea Forge：智能体", "task.idea_forge"),
        ("idea_review", "Idea 评审锦标赛补赛：智能体", "task.idea_review.rerun"),
        ("wiki_bootstrap", "生成今日文献简报：X", "task.wiki.digest"),
        ("wiki_ingest", "补写解读：X", "task.wiki.compile_only"),
        ("daily_feed_sync", "每日新论文抓取（2026-11-28）", "task.daily_feed_sync"),
        ("demo", "随便", None),
    ],
)
def test_task_labels(kind, goal, code):
    label = task_label(kind, goal)
    assert (label or {}).get("code") == code


def test_message_read_only_renders_agent_messages():
    with use_lang("en"):
        msg = VoyageMessageRead.model_validate(
            {
                "id": uuid.uuid4(),
                "run_id": uuid.uuid4(),
                "seq": 1,
                "role": "user",
                "kind": "chat",
                "text": "用户写的话",
                "payload": {"i18n": {"code": "ask.budget"}},
                "created_at": "2026-11-28T00:00:00Z",
            }
        )
        step = VoyageStepRead.model_validate(
            {
                "id": uuid.uuid4(),
                "seq": 0,
                "title": "按查询词检索 arXiv",
                "action": "wiki.search_candidates",
                "params": None,
                "observation": None,
                "verdict": None,
                "status": "pending",
                "tokens": None,
                "started_at": None,
                "finished_at": None,
            }
        )
    assert msg.text == "用户写的话"
    assert step.label == {"code": "step.wiki.search_candidates"}

