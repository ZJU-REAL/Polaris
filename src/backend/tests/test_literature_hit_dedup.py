"""A paper returned more than once in one search (two sources, or one source twice) is one hit."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.models.literature_discovery import LiteratureSearchHit
from app.schemas.literature_discovery import LiteratureCandidate
from app.services.literature.discovery_ranking import merge_candidates
from app.services.literature.runtime import AdapterRegistry, run_discovery
from tests.test_literature_discovery_runtime import FakeAdapter, _create_run

ROCKETQA = "RocketQAv2: A Joint Training Method for Dense Passage Retrieval and Passage Re-ranking"


def _hit(source: str, title: str, **fields) -> LiteratureCandidate:
    return LiteratureCandidate(
        source=source,
        title=title,
        abstract=f"Abstract for {title}",
        authors=[{"name": "Ruiyang Ren"}],
        venue="EMNLP",
        url=f"https://example.test/{source}",
        **{"year": 2021, **fields},
    )


def test_same_title_and_year_or_arxiv_doi_merge_into_one_candidate():
    merged = merge_candidates(
        [
            # OpenAlex returned the conference version and the arXiv version separately
            _hit("openalex", ROCKETQA, doi="10.18653/v1/2021.emnlp-main.224").model_dump(),
            _hit(
                "openalex", ROCKETQA, doi="10.48550/arxiv.2110.07367", arxiv_id="2110.07367"
            ).model_dump(),
            # arXiv itself, with a version suffix and different spacing / case in the title
            _hit(
                "arxiv", ROCKETQA.upper().replace(":", " :"), arxiv_id="2110.07367v2"
            ).model_dump(),
            # Crossref, only the conference DOI
            _hit(
                "crossref", ROCKETQA, doi="https://doi.org/10.18653/V1/2021.EMNLP-MAIN.224"
            ).model_dump(),
        ]
    )
    assert len(merged) == 1
    assert merged[0]["sources"] == ["arxiv", "crossref", "openalex"]
    assert merged[0]["arxiv_id"]


def test_different_years_or_short_generic_titles_stay_apart():
    merged = merge_candidates(
        [
            _hit("openalex", "Dense passage retrieval revisited", year=2021).model_dump(),
            _hit("crossref", "Dense passage retrieval revisited", year=2023).model_dump(),
            # Two different editorials both called "Introduction" in the same year
            {**_hit("openalex", "Introduction", year=2022).model_dump(), "authors": ["A. Li"]},
            {**_hit("crossref", "Introduction", year=2022).model_dump(), "authors": ["B. Wu"]},
        ]
    )
    assert len(merged) == 4


@pytest.mark.asyncio
async def test_a_search_stores_one_hit_per_paper_with_every_source(client):
    run_id, _, _ = await _create_run(
        client,
        source_config={"sources": ["openalex", "crossref"]},
        requested_count=5,
        candidate_budget=10,
    )
    openalex = FakeAdapter(
        "openalex",
        [
            _hit("openalex", ROCKETQA, doi="10.18653/v1/2021.emnlp-main.224"),
            _hit("openalex", ROCKETQA, doi="10.48550/arxiv.2110.07367", arxiv_id="2110.07367"),
            _hit("openalex", "Structural impact response of plates", year=2020),
        ],
    )
    crossref = FakeAdapter(
        "crossref", [_hit("crossref", ROCKETQA, doi="10.18653/v1/2021.emnlp-main.224")]
    )
    async with get_sessionmaker()() as session:
        run = await run_discovery(
            session,
            run_id,
            registry=AdapterRegistry((openalex, crossref)),
            now=datetime(2026, 8, 26, tzinfo=UTC),
        )
        assert run.progress["deduplicated"] == 2
        hits = list(
            (
                await session.execute(
                    select(LiteratureSearchHit).where(LiteratureSearchHit.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
    titles = sorted(hit.title for hit in hits)
    assert titles == sorted([ROCKETQA, "Structural impact response of plates"])
    rocket = next(hit for hit in hits if hit.title == ROCKETQA)
    assert rocket.metadata_snapshot["sources"] == ["crossref", "openalex"]
