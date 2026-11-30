"""A library's concept list counts the papers in that library, like the concept page does."""

import uuid

import pytest
from sqlalchemy import insert

from app.core.db import get_sessionmaker
from app.models.library_direction import LibraryPaper
from app.models.paper import CONCEPT_STATUS_ACTIVE, Concept, new_paper, paper_concepts
from tests.conftest import register_and_login


async def _library(client, headers, name: str) -> str:
    resp = await client.post(
        "/api/libraries", json={"name": name, "statement": name}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _seed(library_papers: dict[str, list[list[str]]]) -> dict[str, uuid.UUID]:
    """library id -> papers, each paper given as the concept names it uses."""
    async with get_sessionmaker()() as session:
        concepts: dict[str, Concept] = {}
        for papers in library_papers.values():
            for names in papers:
                for name in names:
                    if name not in concepts:
                        concepts[name] = Concept(
                            name=name,
                            slug=f"{name}-{uuid.uuid4().hex[:6]}",
                            category="method",
                            definition=f"{name} definition",
                            status=CONCEPT_STATUS_ACTIVE,
                        )
                        session.add(concepts[name])
        await session.flush()
        for library_id, papers in library_papers.items():
            for index, names in enumerate(papers):
                paper = new_paper(
                    source="manual",
                    title=f"{library_id[:8]} paper {index}",
                    dedup_key=f"t:{uuid.uuid4().hex}",
                )
                session.add(paper)
                await session.flush()
                session.add(
                    LibraryPaper(
                        library_id=uuid.UUID(library_id), paper_id=paper.id, status="compiled"
                    )
                )
                for name in names:
                    await session.execute(
                        insert(paper_concepts).values(
                            paper_id=paper.id, concept_id=concepts[name].id
                        )
                    )
        await session.commit()
        return {name: concept.id for name, concept in concepts.items()}


@pytest.mark.asyncio
async def test_concept_counts_and_related_concepts_are_per_library(client):
    token = await register_and_login(client, email=f"cc-{uuid.uuid4().hex}@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    mine = await _library(client, headers, "Mine")
    other = await _library(client, headers, "Other")
    ids = await _seed(
        {
            mine: [["Dense retrieval", "Contrastive loss"]],
            other: [
                ["Dense retrieval", "Re-ranking"],
                ["Dense retrieval", "Re-ranking"],
                ["Dense retrieval"],
            ],
        }
    )

    listed = await client.get(f"/api/libraries/{mine}/concepts", headers=headers)
    assert listed.status_code == 200, listed.text
    counts = {row["name"]: row["paper_count"] for row in listed.json()}
    assert counts == {"Dense retrieval": 1, "Contrastive loss": 1}

    detail = await client.get(
        f"/api/concepts/{ids['Dense retrieval']}",
        params={"library_id": mine},
        headers=headers,
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["paper_count"] == len(body["papers"]) == counts["Dense retrieval"]
    # Related concepts come from this library's papers only
    assert [row["name"] for row in body["related"]] == ["Contrastive loss"]

    # The library search's concept hits use the same count
    found = await client.get(
        f"/api/libraries/{mine}/search", params={"q": "Dense", "mode": "keyword"}, headers=headers
    )
    assert found.status_code == 200, found.text
    assert [(c["name"], c["paper_count"]) for c in found.json()["concepts"]] == [
        ("Dense retrieval", 1)
    ]

    # Without a library the concept page still covers every library
    unscoped = await client.get(f"/api/concepts/{ids['Dense retrieval']}", headers=headers)
    assert unscoped.json()["paper_count"] == 4
