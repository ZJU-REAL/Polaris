"""Batch add: why a paper was not added is a code + params, shown in the reader's language."""

import json
import uuid

import httpx

from app.core.events import paper_task_log_key
from app.services import paper_enrich
from app.services import paper_import as paper_import_service
from tests.conftest import make_project_with_library, register_and_login

NO_TITLE = "@article{missing, author={Nobody}}"


async def _start(client, monkeypatch, *, lang: str):
    real_add = paper_import_service.add_manual_paper_to_library

    async def add(session, **kwargs):  # noqa: ANN003
        if kwargs.get("doi") == "10.1000/offline":
            raise httpx.ConnectError("connection refused")
        return await real_add(session, **kwargs)

    monkeypatch.setattr(paper_import_service, "add_manual_paper_to_library", add)
    token = await register_and_login(client, email=f"batch-{uuid.uuid4().hex}@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    _project_id, library_id = await make_project_with_library(client, headers, name="batch-errors")
    resp = await client.post(
        f"/api/libraries/{library_id}/paper-imports/batch",
        json={
            "items": [
                {"bibtex": NO_TITLE},
                {"corpus_id": "abc"},
                {"doi": "10.1000/offline"},
            ]
        },
        headers={**headers, "Accept-Language": lang},
    )
    assert resp.status_code == 202, resp.text
    task_id = resp.json()["task_id"]
    await paper_enrich.await_task(task_id)
    return task_id, headers


async def _items(fake_redis, task_id):
    events = [
        json.loads(raw) for raw in await fake_redis.lrange(paper_task_log_key(task_id), 0, -1)
    ]
    return [event["data"] for event in events if event["event"] == "batch_item"]


async def test_batch_item_errors_are_coded_and_rendered_in_the_request_language(
    client, fake_redis, monkeypatch
):
    task_id, headers = await _start(client, monkeypatch, lang="en")
    invalid_bib, invalid_corpus, failed = await _items(fake_redis, task_id)

    assert invalid_bib["status"] == "invalid"
    assert invalid_bib["error_code"] == "import.bibtex_no_title"
    assert invalid_bib["error"] == "The BibTeX entry has no title"
    assert invalid_bib["error_detail"] == "bibtex 条目缺少 title"

    assert invalid_corpus["error_code"] == "import.corpus_id_invalid"
    assert invalid_corpus["error"] == "A Corpus ID is a positive number, such as 13756489"

    # Unexpected failures say what kind of failure it was; the exception stays in detail
    assert failed["status"] == "failed"
    assert failed["error_code"] == "error.code.NETWORK"
    assert failed["error"] == "Network connection failed"
    assert failed["error_detail"] == "ConnectError: connection refused"

    # The event stream renders the stored codes again for whoever is reading it
    resp = await client.get(
        f"/api/paper-tasks/{task_id}/events", headers={**headers, "Accept-Language": "zh"}
    )
    streamed = [
        json.loads(line[len("data: ") :])
        for line in resp.text.splitlines()
        if line.startswith("data: ") and '"error_code"' in line
    ]
    assert [item["error"] for item in streamed] == [
        "bibtex 条目缺少 title",
        "Corpus ID 必须是正整数，例如 13756489",
        "网络连接失败",
    ]


async def test_single_add_parse_error_detail_follows_the_request_language(client):
    token = await register_and_login(client, email=f"single-{uuid.uuid4().hex}@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    _project_id, library_id = await make_project_with_library(client, headers, name="single")
    for lang, expected in (
        ("en", "PARSE_FAILED: The BibTeX entry has no title"),
        ("zh", "PARSE_FAILED: bibtex 条目缺少 title"),
    ):
        resp = await client.post(
            f"/api/libraries/{library_id}/papers",
            json={"bibtex": NO_TITLE},
            headers={**headers, "Accept-Language": lang},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == expected
