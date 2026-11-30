"""Search results explain themselves in words; the scoring numbers sit in their own field."""

import re
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.models.library_direction import LibraryPaper
from app.models.literature_discovery import LiteratureSearchHit
from app.services.literature.runtime import AdapterRegistry, run_discovery
from tests.test_literature_discovery_runtime import FakeAdapter, _candidate, _create_run

FORMULA = re.compile(r"[a-z_]+\s*=\s*-?\d")

# A hit as an earlier engine stored it (real row from a keyword search)
LEGACY_SCORES = {
    "relevance": 0.266667,
    "evidence_quality": 0.706667,
    "impact": 0.0,
    "novelty": 0.862745,
    "recency": 0.9,
    "overall": 0.437608,
    "tier": "exploratory",
    "reasons": [
        "relevance=0.187 (weight=0.450)",
        "evidence_quality=0.707 (weight=0.200)",
        "impact=0.000 (weight=0.150)",
        "novelty=0.863 (weight=0.100)",
        "recency=0.900 (weight=0.100)",
        "model_relevance=0.267",
    ],
    "scoring_version": "literature-quality-v2",
}


async def _legacy_hit(run_id: uuid.UUID, **fields) -> uuid.UUID:
    async with get_sessionmaker()() as session:
        hit = LiteratureSearchHit(
            run_id=run_id,
            source="crossref",
            dedup_key=f"doi:10.1145/{uuid.uuid4().hex}",
            title="Study on LLMs for Promptagator-Style Dense Retriever Training",
            year=2025,
            citation_count=120,
            scores=LEGACY_SCORES,
            metadata_snapshot={"sources": ["crossref", "openalex"]},
            **fields,
        )
        session.add(hit)
        await session.commit()
        return hit.id


async def _list(client, headers, library_id, run_id, lang):
    resp = await client.get(
        f"/api/libraries/{library_id}/literature/runs/{run_id}/hits",
        headers={**headers, "Accept-Language": lang},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


@pytest.mark.asyncio
async def test_hit_reasons_are_sentences_in_the_request_language(client):
    run_id, headers, library_id = await _create_run(client, source_config={"sources": ["openalex"]})
    await _legacy_hit(run_id)

    [zh] = await _list(client, headers, library_id, run_id, "zh")
    assert zh["reasons"] == [
        "与检索主题关系不大",
        "被引 120 次",
        "2025 年的新工作",
        "2 个来源都检索到了",
    ]
    # Old clients read scores.reasons: no formula there either
    assert zh["scores"]["reasons"] == zh["reasons"]
    assert not any(FORMULA.search(reason) for reason in zh["scores"]["reasons"])
    assert [item["code"] for item in zh["reasons_i18n"]] == [
        "discovery.reason.relevance_low",
        "discovery.reason.cited",
        "discovery.reason.recent",
        "discovery.reason.sources",
    ]
    # The numbers are kept, separately: final value of each dimension and its weight
    assert zh["score_breakdown"]["relevance"] == {"value": 0.266667, "weight": 0.45}
    assert zh["score_breakdown"]["recency"] == {"value": 0.9, "weight": 0.1}

    [en] = await _list(client, headers, library_id, run_id, "en")
    assert en["reasons"] == [
        "Only loosely related to the search topic",
        "Cited 120 times",
        "Recent work from 2025",
        "Found in 2 sources",
    ]


@pytest.mark.asyncio
async def test_a_written_reason_is_shown_as_it_is(client):
    run_id, headers, library_id = await _create_run(client, source_config={"sources": ["openalex"]})
    async with get_sessionmaker()() as session:
        session.add(
            LiteratureSearchHit(
                run_id=run_id,
                source="openalex",
                dedup_key=f"title:{uuid.uuid4().hex}",
                title="A paper with a reason",
                scores={**LEGACY_SCORES, "reasons": [], "reason": "Uses the same benchmark."},
            )
        )
        await session.commit()
    [hit] = await _list(client, headers, library_id, run_id, "en")
    assert hit["reasons"] == ["Uses the same benchmark."]
    assert hit["reasons_i18n"] == []


@pytest.mark.asyncio
async def test_new_hits_store_the_numbers_apart_from_reasons(client):
    run_id, headers, library_id = await _create_run(
        client, source_config={"sources": ["openalex"]}, requested_count=1
    )
    adapter = FakeAdapter("openalex", [_candidate("openalex", "Structural impact response")])
    async with get_sessionmaker()() as session:
        await run_discovery(
            session,
            run_id,
            registry=AdapterRegistry((adapter,)),
            now=datetime(2026, 8, 26, tzinfo=UTC),
        )
        hit = await session.scalar(
            select(LiteratureSearchHit).where(LiteratureSearchHit.run_id == run_id)
        )
        scores = dict(hit.scores)
    assert not any(FORMULA.search(str(reason)) for reason in scores["reasons"])
    assert set(scores["breakdown"]) >= {"relevance", "evidence_quality", "impact"}
    assert scores["breakdown"]["relevance"]["weight"] == pytest.approx(0.45)

    [listed] = await _list(client, headers, library_id, run_id, "en")
    assert listed["reasons"] and not any(FORMULA.search(r) for r in listed["reasons"])
    assert listed["score_breakdown"]["relevance"]["weight"] == pytest.approx(0.45)


@pytest.mark.asyncio
async def test_promoting_a_hit_does_not_store_the_formula_as_its_reason(client):
    run_id, headers, library_id = await _create_run(client, source_config={"sources": ["openalex"]})
    hit_id = await _legacy_hit(run_id)
    resp = await client.post(
        f"/api/libraries/{library_id}/literature/runs/{run_id}/promote",
        json={"hit_ids": [str(hit_id)]},
        headers={**headers, "Accept-Language": "en"},
    )
    assert resp.status_code == 201, resp.text
    async with get_sessionmaker()() as session:
        reason = await session.scalar(
            select(LibraryPaper.relevance_reason).where(
                LibraryPaper.library_id == uuid.UUID(library_id)
            )
        )
    # enrichment may have rescored it with the model since; either way it is not a formula
    assert reason and not FORMULA.search(reason)
