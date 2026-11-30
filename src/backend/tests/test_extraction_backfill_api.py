"""POST /libraries/{id}/extractions/backfill: methods and open questions, on request."""

import json
import uuid

from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.core.events import paper_task_log_key
from app.models.paper_extraction import PaperExtraction
from app.services import paper_enrich
from tests.conftest import add_paper, make_project_with_library, register_and_login

FULL_TEXT = """Backfill Probe Paper

Introduction

We study how dense retrievers are trained and where they still fail.

Method

A contrastive training recipe with hard negatives and a re-ranking stage.
"""


async def _extractions(paper_id: uuid.UUID) -> list[str]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(PaperExtraction.schema_id).where(PaperExtraction.paper_id == paper_id)
        )
        return sorted(rows.scalars())


async def test_backfill_extracts_methods_and_gaps_for_library_papers_with_full_text(
    client, fake_redis, tmp_path
):
    token = await register_and_login(client, email=f"bf-{uuid.uuid4().hex}@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    project_id, library_id = await make_project_with_library(client, headers, name="bf")

    def fulltext() -> str:
        path = tmp_path / f"{uuid.uuid4().hex}.txt"
        path.write_text(FULL_TEXT, encoding="utf-8")
        return str(path)

    async with get_sessionmaker()() as session:
        pid = uuid.UUID(project_id)
        todo = await add_paper(
            session,
            project_id=pid,
            title="Needs extraction",
            status="compiled",
            full_text_path=fulltext(),
        )
        done = await add_paper(
            session,
            project_id=pid,
            title="Already extracted",
            status="scored",
            full_text_path=fulltext(),
        )
        for schema_id in ("method", "gaps"):
            session.add(
                PaperExtraction(paper_id=done.id, schema_id=schema_id, payload={"purpose": "x"})
            )
        no_text = await add_paper(session, project_id=pid, title="No full text", status="scored")
        trashed = await add_paper(
            session,
            project_id=pid,
            title="In the trash",
            status="excluded",
            full_text_path=fulltext(),
        )
        await session.commit()
        ids = {p.title: p.id for p in (todo, done, no_text, trashed)}

    state = await client.get(f"/api/libraries/{library_id}/extractions/backfill", headers=headers)
    assert state.status_code == 200, state.text
    assert state.json() == {"task_id": None, "running": False, "pending": 1, "with_fulltext": 2}

    resp = await client.post(f"/api/libraries/{library_id}/extractions/backfill", headers=headers)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["task_id"] and body["running"] is True and body["pending"] == 1
    await paper_enrich.await_task(body["task_id"])

    events = [
        json.loads(raw)
        for raw in await fake_redis.lrange(paper_task_log_key(body["task_id"]), 0, -1)
    ]
    progress = [e["data"] for e in events if e["event"] == "extraction_progress"]
    assert [p["done"] for p in progress] == [0, 1]
    assert events[-1] == {
        "event": "done",
        "data": {"total": 1, "done": 1, "extracted": 1, "skipped": 0, "failed": 0},
    }

    # Only the two schemas the Methods and Open questions views read, only where needed
    assert await _extractions(ids["Needs extraction"]) == ["gaps", "method"]
    assert await _extractions(ids["Already extracted"]) == ["gaps", "method"]
    assert await _extractions(ids["No full text"]) == []
    assert await _extractions(ids["In the trash"]) == []

    methods = await client.get(f"/api/libraries/{library_id}/methods", headers=headers)
    assert str(ids["Needs extraction"]) in {card["paper_id"] for card in methods.json()}

    # Idempotent: nothing left, so no task and no model calls
    again = await client.post(f"/api/libraries/{library_id}/extractions/backfill", headers=headers)
    assert again.status_code == 202, again.text
    assert again.json() == {"task_id": None, "running": False, "pending": 0, "with_fulltext": 2}
