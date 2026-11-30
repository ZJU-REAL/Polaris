"""Papers picked from search results land in the library (Papers list and counts)."""

import uuid

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, select, text

from alembic import command
from app.core.db import get_sessionmaker
from app.models.library_direction import LibraryPaper
from app.models.literature_discovery import LiteratureSearchHit
from app.models.paper import new_paper
from tests.test_literature_discovery_runtime import _create_run
from tests.test_migrations import BACKEND_DIR, _insert


async def _hits(run_id: uuid.UUID, titles: list[str]) -> list[uuid.UUID]:
    async with get_sessionmaker()() as session:
        rows = [
            LiteratureSearchHit(
                run_id=run_id,
                source="openalex",
                dedup_key=f"title:{uuid.uuid4().hex}",
                title=title,
                year=2023,
                scores={"relevance": 0.4, "overall": 0.5},
            )
            for title in titles
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


@pytest.mark.asyncio
async def test_picked_hits_show_up_in_the_papers_list(client):
    run_id, headers, library_id = await _create_run(client, source_config={"sources": ["openalex"]})
    hit_ids = await _hits(run_id, ["Picked paper one", "Picked paper two"])

    resp = await client.post(
        f"/api/libraries/{library_id}/literature/runs/{run_id}/promote",
        json={"hit_ids": [str(h) for h in hit_ids]},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    assert {row["status"] for row in resp.json()} == {"promoted"}

    # The default Papers list (status group "library") is what the page and its count show
    listed = await client.get(f"/api/libraries/{library_id}/papers", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 2
    assert {item["title"] for item in listed.json()["items"]} == {
        "Picked paper one",
        "Picked paper two",
    }
    async with get_sessionmaker()() as session:
        statuses = (
            await session.execute(
                select(LibraryPaper.status).where(LibraryPaper.library_id == uuid.UUID(library_id))
            )
        ).scalars()
        assert set(statuses) == {"included"}


@pytest.mark.asyncio
async def test_picking_a_paper_the_library_only_had_as_a_candidate_includes_it(client):
    run_id, headers, library_id = await _create_run(client, source_config={"sources": ["openalex"]})
    async with get_sessionmaker()() as session:
        paper = new_paper(source="openalex", title="Already a candidate", year=2022)
        session.add(paper)
        await session.flush()
        session.add(
            LibraryPaper(library_id=uuid.UUID(library_id), paper_id=paper.id, status="candidate")
        )
        hit = LiteratureSearchHit(
            run_id=run_id,
            paper_id=paper.id,
            source="openalex",
            dedup_key=f"title:{uuid.uuid4().hex}",
            title="Already a candidate",
            year=2022,
        )
        session.add(hit)
        await session.commit()
        hit_id, paper_id = hit.id, paper.id

    resp = await client.post(
        f"/api/libraries/{library_id}/literature/runs/{run_id}/promote",
        json={"hit_ids": [str(hit_id)]},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    async with get_sessionmaker()() as session:
        status = await session.scalar(
            select(LibraryPaper.status).where(
                LibraryPaper.library_id == uuid.UUID(library_id),
                LibraryPaper.paper_id == paper_id,
            )
        )
    assert status == "included"


def test_migration_includes_memberships_created_by_earlier_picks(tmp_path):
    """Upgrading fixes the memberships earlier picks left as candidates, and only those."""
    db_path = tmp_path / "picks.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path}")
    command.upgrade(cfg, "7a2c4e8b1f60")

    ids = {
        name: f"{i:032x}"
        for i, name in enumerate(
            ["lib", "other_lib", "run", "picked", "found", "scored", "elsewhere"], start=1
        )
    }
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            for lib in ("lib", "other_lib"):
                _insert(conn, "direction_libraries", id=ids[lib], name=lib)
            _insert(conn, "literature_search_runs", id=ids["run"], library_id=ids["lib"])
            for paper in ("picked", "found", "scored", "elsewhere"):
                _insert(conn, "papers", id=ids[paper], title=paper)
            # picked: a promoted hit of this library's run → the membership it created
            _insert(
                conn,
                "literature_search_hits",
                run_id=ids["run"],
                paper_id=ids["picked"],
                status="promoted",
                title="picked",
                dedup_key="title:picked",
            )
            # scored: also picked, but a literature task has scored it since
            _insert(
                conn,
                "literature_search_hits",
                run_id=ids["run"],
                paper_id=ids["scored"],
                status="promoted",
                title="scored",
                dedup_key="title:scored",
            )
            # elsewhere: picked in this library, but this row is another library's candidate
            _insert(
                conn,
                "literature_search_hits",
                run_id=ids["run"],
                paper_id=ids["elsewhere"],
                status="promoted",
                title="elsewhere",
                dedup_key="title:elsewhere",
            )
            for paper, lib, status in (
                ("picked", "lib", "candidate"),
                ("found", "lib", "candidate"),  # found by a task, never picked
                ("scored", "lib", "scored"),
                ("elsewhere", "other_lib", "candidate"),
            ):
                _insert(
                    conn,
                    "library_papers",
                    library_id=ids[lib],
                    paper_id=ids[paper],
                    status=status,
                )
    finally:
        engine.dispose()

    command.upgrade(cfg, "3e8b5d1a7c42")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            rows = {
                (row[0], row[1]): row[2]
                for row in conn.execute(
                    text("SELECT library_id, paper_id, status FROM library_papers")
                )
            }
    finally:
        engine.dispose()
    assert rows == {
        (ids["lib"], ids["picked"]): "included",
        (ids["lib"], ids["found"]): "candidate",
        (ids["lib"], ids["scored"]): "scored",
        (ids["other_lib"], ids["elsewhere"]): "candidate",
    }
