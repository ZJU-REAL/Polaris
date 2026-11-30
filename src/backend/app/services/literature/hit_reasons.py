"""检索结果「为什么推荐这篇」：给人看的话，和打分的数字分开放。

排序时引擎记下的 ``scores.reasons`` 一直是打分公式本身（``relevance=0.187 (weight=0.450)``
……），前端原样显示出来就是一行公式；而重排序模型只回分数、不写理由，所以绝大多数
结果根本没有「模型写的理由」可显示。

这里从分项得分里挑出说得出口的几条（与主题的相关程度、被引次数、是不是新近的工作、
几个来源都检索到、是否跨学科），每条是 ``core/texts.py`` 的 code + 参数，按请求语言
渲染。数字另放在 ``score_breakdown``：每个维度的分值和权重，给需要的界面或调试用。

模型写的自由文本理由（以后的排序器可能会写，老数据里的 ``reason`` / ``rationale``）
照旧原样优先显示——它们不翻译，留在内容的语言里。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.core.texts import coded, render

#: 排序打分里的维度（与 discovery_ranking.DEFAULT_SCORE_WEIGHTS 同一组）
SCORE_DIMENSIONS = ("relevance", "evidence_quality", "impact", "novelty", "recency")

# 「名字=数字」形状的条目是机器写的打分记录，不是理由
_MACHINE_ENTRY_RE = re.compile(r"^\s*[a-z_]+\s*=", re.IGNORECASE)
_FORMULA_RE = re.compile(
    r"^\s*(?P<name>[a-z_]+)\s*=\s*(?P<value>-?\d+(?:\.\d+)?)"
    r"(?:\s*\(weight=(?P<weight>-?\d+(?:\.\d+)?)\))?",
    re.IGNORECASE,
)
# 跨学科重排写下的英文标签：认得的换成一句话，另一个（单学科）不值得说
_LABEL_CODES = {"cross-discipline bridge evidence": "discovery.reason.bridge"}
_SILENT_LABELS = {"single-discipline support"}

RELEVANCE_HIGH = 0.6
RELEVANCE_SOME = 0.3
CITED_MIN = 50
RECENT_MIN = 0.8  # recency 维度：1 − 距今年数 / 10，≥ 0.8 即近两年内


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _entries(scores: Mapping[str, Any]) -> list[str]:
    reasons = scores.get("reasons")
    if isinstance(reasons, list):
        return [str(item).strip() for item in reasons if str(item).strip()]
    return []


def written_reasons(scores: Mapping[str, Any] | None) -> list[str]:
    """人或模型写的理由（自由文本）；打分公式和机器标签不算。"""
    if not isinstance(scores, Mapping):
        return []
    out = [
        entry
        for entry in _entries(scores)
        if not _MACHINE_ENTRY_RE.match(entry)
        and entry not in _LABEL_CODES
        and entry not in _SILENT_LABELS
    ]
    for key in ("reason", "rationale"):
        value = scores.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in out:
            out.append(value.strip())
    return out


def score_breakdown(scores: Mapping[str, Any] | None) -> dict[str, dict[str, float]]:
    """每个打分维度的分值与权重。分值取最终的分项得分（模型重排后的相关度也在这里）；
    权重优先取写入时记下的 ``breakdown``，老数据从公式条目里读。"""
    if not isinstance(scores, Mapping):
        return {}
    stored = scores.get("breakdown")
    if isinstance(stored, Mapping):
        return {
            str(name): {
                key: float(number)
                for key in ("value", "weight")
                if (number := _number(item.get(key))) is not None
            }
            for name, item in stored.items()
            if isinstance(item, Mapping)
        }
    weights: dict[str, float] = {}
    for entry in _entries(scores):
        match = _FORMULA_RE.match(entry)
        if match and match.group("weight") is not None:
            weights[match.group("name").lower()] = float(match.group("weight"))
    out: dict[str, dict[str, float]] = {}
    for name in SCORE_DIMENSIONS:
        value = _number(scores.get(name))
        if value is None:
            continue
        out[name] = {"value": value}
        if name in weights:
            out[name]["weight"] = weights[name]
    return out


def stored_scores_fields(
    reasons: list[str] | tuple[str, ...],
    dimensions: Mapping[str, float],
    weights: Mapping[str, float],
) -> dict[str, Any]:
    """写入检索结果时 ``scores`` 里的 ``reasons`` 与 ``breakdown``：公式条目不再当理由存，
    数字进 ``breakdown``（每个维度的分值与权重）。"""
    return {
        "reasons": [str(r) for r in reasons if str(r).strip() and not _MACHINE_ENTRY_RE.match(r)],
        "breakdown": {
            name: {
                "value": float(value),
                **({"weight": float(weights[name])} if name in weights else {}),
            }
            for name, value in dimensions.items()
        },
    }


def reason_codes(
    scores: Mapping[str, Any] | None,
    *,
    citation_count: int | None = None,
    year: int | None = None,
    sources: list[str] | None = None,
) -> list[dict[str, Any]]:
    """从分项得分里挑出说得出口的几条，每条一个 code（core/texts.py）。"""
    scores = scores if isinstance(scores, Mapping) else {}
    out: list[dict[str, Any]] = []
    relevance = _number(scores.get("relevance"))
    if relevance is not None:
        if relevance >= RELEVANCE_HIGH:
            out.append(coded("discovery.reason.relevance_high"))
        elif relevance >= RELEVANCE_SOME:
            out.append(coded("discovery.reason.relevance_some"))
        else:
            out.append(coded("discovery.reason.relevance_low"))
    if citation_count is not None and citation_count >= CITED_MIN:
        out.append(coded("discovery.reason.cited", count=int(citation_count)))
    recency = _number(scores.get("recency"))
    if year is not None and recency is not None and recency >= RECENT_MIN:
        out.append(coded("discovery.reason.recent", year=int(year)))
    distinct_sources = sorted({str(s).lower() for s in sources or [] if str(s).strip()})
    if len(distinct_sources) >= 2:
        out.append(coded("discovery.reason.sources", count=len(distinct_sources)))
    for entry in _entries(scores):
        code = _LABEL_CODES.get(entry)
        if code and coded(code) not in out:
            out.append(coded(code))
    return out


def hit_reason_view(
    scores: Mapping[str, Any] | None,
    *,
    citation_count: int | None = None,
    year: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """一条检索结果的理由三件套：``reasons``（按语言渲染好的短句）、``reasons_i18n``
    （code + 参数，界面也可以自己出文案）、``score_breakdown``（数字）。

    有人或模型写的理由时只给它们（``reasons_i18n`` 为空）；否则给按分项得分挑的几条。
    """
    breakdown = score_breakdown(scores)
    written = written_reasons(scores)
    if written:
        return {"reasons": written, "reasons_i18n": [], "score_breakdown": breakdown}
    sources = metadata.get("sources") if isinstance(metadata, Mapping) else None
    codes = reason_codes(
        scores,
        citation_count=citation_count,
        year=year,
        sources=list(sources) if isinstance(sources, list) else None,
    )
    return {
        "reasons": [text for code in codes if (text := render(code, lang=lang))],
        "reasons_i18n": codes,
        "score_breakdown": breakdown,
    }
