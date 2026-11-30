"""结构化验收检查注册表（docs/task-system.md §7（原 voyage-loop.md §6））。

Sextant 从「LLM 裁判」变成「检查执行器」：确定性检查先跑、任一失败直接 fail
（不花 LLM），只有 ``llm_rubric`` 类检查交回 Sextant 走 LLM 判定。
失败 reason 必须 actionable（哪条 check、期望什么、实际什么）——它是重试与
重规划的诊断输入。

检查项格式（步骤 acceptance.checks 列表元素）::

    {"kind": "no_error"}
    {"kind": "exit_code", "value": 0}
    {"kind": "artifact_exists", "key": "artifacts.demo-report.md"}   # checkpoint 点路径
    {"kind": "schema_valid", "field": "plan", "required_keys": ["primary_metric"]}
    {"kind": "metric", "name": "accuracy", "op": ">=", "value": 0.8}
    {"kind": "min_count", "field": "papers", "value": 1}
    {"kind": "llm_rubric", "rubric": "分析是否覆盖了目标的关键问题"}
"""

from collections.abc import Callable
from typing import Any

from app.core.texts import coded, say

DETERMINISTIC_CHECK_KINDS = frozenset(
    {"no_error", "exit_code", "artifact_exists", "schema_valid", "metric", "min_count"}
)
CHECK_KINDS = DETERMINISTIC_CHECK_KINDS | {"llm_rubric"}

_OPS: dict[str, Callable[[float, float], bool]] = {
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
}


def _dig(data: Any, dotted: str) -> Any:
    """点路径取值（``artifacts.demo-report.md`` 先整段再逐级，容忍键里带点）。"""
    if not isinstance(data, dict):
        return None
    if dotted in data:
        return data[dotted]
    current: Any = data
    parts = dotted.split(".")
    for i, part in enumerate(parts):
        if not isinstance(current, dict):
            return None
        rest = ".".join(parts[i:])
        if rest in current:  # 剩余整段作为键（文件名等带点的键）
            return current[rest]
        current = current.get(part)
    return current


Problem = dict[str, Any]  # core/texts.py 的 {code, params}：哪条检查、期望与实际


def _check_no_error(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    error = observation.get("error")
    return coded("check.no_error", error=str(error)) if error else None


def _check_exit_code(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    expected = int(check.get("value", 0))
    actual = observation.get("exit_code")
    if actual is None:
        return coded("check.exit_code_missing", expected=expected)
    if int(actual) != expected:
        return coded("check.exit_code", actual=actual, expected=expected)
    return None


def _check_artifact_exists(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    key = str(check.get("key") or "")
    value = _dig(checkpoint, key)
    if value is None or value == "" or value == [] or value == {}:
        return coded("check.artifact_missing", key=repr(key))
    return None


def _check_schema_valid(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    field = str(check.get("field") or "")
    data = _dig(observation, field) if field else observation
    name = field or "<observation>"
    if not isinstance(data, dict):
        return coded("check.not_object", field=name, type=type(data).__name__)
    required = check.get("required_keys") or []
    missing = [k for k in required if k not in data]
    if missing:
        return coded("check.missing_keys", field=name, missing=str(missing))
    return None


def _check_metric(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    name = str(check.get("name") or "")
    op = str(check.get("op") or ">=")
    target = check.get("value")
    if op not in _OPS or target is None:
        return coded("check.metric_config", op=repr(op), value=repr(target))
    metrics = observation.get("metrics")
    value = metrics.get(name) if isinstance(metrics, dict) else None
    if value is None:
        return coded("check.metric_missing", name=name, op=op, target=target)
    try:
        ok = _OPS[op](float(value), float(target))
    except (TypeError, ValueError):
        return coded("check.metric_not_number", name=name, value=repr(value))
    if ok:
        return None
    return coded("check.metric_failed", name=name, value=value, op=op, target=target)


def _check_min_count(check: dict, observation: dict, checkpoint: dict) -> Problem | None:
    """字段数量 ≥ value。observation 里没有就去 checkpoint 找。

    回落是为了让这条检查能用在 **voyage 级完成标准**上：``_finalize`` 求值时
    observation 恒为 None（没有"当前步骤"可言），只有 checkpoint。没有回落的话，
    完成标准里只能用 artifact_exists 判「某个键非空」，判不了「至少有 N 个」。
    """
    field = str(check.get("field") or "")
    minimum = int(check.get("value", 1))
    value = _dig(observation, field)
    if value is None:
        value = _dig(checkpoint, field)
    if isinstance(value, int | float):
        count = int(value)
    elif isinstance(value, list | dict | str):
        count = len(value)
    else:
        return coded("check.count_missing", field=field, minimum=minimum)
    if count < minimum:
        return coded("check.count_low", field=field, count=count, minimum=minimum)
    return None


def coded_verdict(passed: bool, code: str, **params: Any) -> dict[str, Any]:
    """一条结论：reason 是中文原文，i18n 是它的 code + 参数（读的时候按语言渲染）。"""
    reason, i18n = say(code, **params)
    return {"passed": passed, "reason": reason, "i18n": i18n}


_CHECKERS: dict[str, Callable[[dict, dict, dict], Problem | None]] = {
    "no_error": _check_no_error,
    "exit_code": _check_exit_code,
    "artifact_exists": _check_artifact_exists,
    "schema_valid": _check_schema_valid,
    "metric": _check_metric,
    "min_count": _check_min_count,
}


def validate_checks(raw: Any) -> list[dict[str, Any]]:
    """校验计划里的 checks 声明；非法抛 ValueError（Navigator 计划校验用）。"""
    if not isinstance(raw, list):
        raise ValueError("checks must be a list")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"check {i} is not an object")
        kind = item.get("kind")
        if kind not in CHECK_KINDS:
            raise ValueError(f"check {i} has unknown kind: {kind!r}")
        out.append(item)
    return out


def run_deterministic_checks(
    checks: list[dict[str, Any]],
    *,
    observation: dict[str, Any] | None,
    checkpoint: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """跑全部确定性检查。

    返回 (verdict, pending_rubrics)：
    - 任一确定性检查失败 → (fail verdict, [])，reason 指明哪条检查、期望与实际；
    - 全部通过且无 llm_rubric → (pass verdict, [])；
    - 全部通过但有 llm_rubric → (None, rubrics)，由 Sextant 走 LLM 判定。
    """
    obs = observation if isinstance(observation, dict) else {}
    cp = checkpoint if isinstance(checkpoint, dict) else {}
    rubrics: list[dict[str, Any]] = []
    passed_kinds: list[str] = []
    for check in checks:
        kind = str(check.get("kind") or "")
        if kind == "llm_rubric":
            rubrics.append(check)
            continue
        checker = _CHECKERS.get(kind)
        if checker is None:
            return coded_verdict(False, "verdict.check_unknown", kind=repr(kind)), []
        problem = checker(check, obs, cp)
        if problem:
            return coded_verdict(False, "verdict.check_failed", kind=kind, error=problem), []
        passed_kinds.append(kind)
    if rubrics:
        return None, rubrics
    summary = "、".join(passed_kinds) or "无"
    return coded_verdict(True, "verdict.checks_passed", summary=summary), []
