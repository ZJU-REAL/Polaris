"""Pinyin-transliterated titles never reach a proposal as evidence (see test_idea_proposal)."""

import uuid

from app.agents.voyage.actions_proposal import (
    NoveltyComparisonOut,
    _comparisons_with_real_titles,
)
from app.core.db import get_sessionmaker
from app.models.idea import Idea
from app.services.transliteration import looks_transliterated
from tests.conftest import register_and_login

PINYIN = "dan bai zhi jie gou fen xi zhi bei jian ding yu wei liang ce xu"


def test_pinyin_with_tone_marks_is_recognised():
    assert looks_transliterated("Dàn bái zhì jié gòu fēn xī zhì bèi")
    assert looks_transliterated("Lǜ huà wù de fēn xī yǔ jiǎn cè")
    assert not looks_transliterated("Café Società: Études on Retrieval Models")


def test_novelty_comparisons_keep_only_titles_from_the_list():
    similar = [
        {"title": "蛋白质结构分析"},
        {"title": "Joint Retriever Training for Generation"},
    ]
    kept = _comparisons_with_real_titles(
        [
            # the model transliterated the Chinese title from the list
            NoveltyComparisonOut(title="dan bai zhi jie gou fen xi", difference="d1"),
            NoveltyComparisonOut(title="Joint Retriever Training for Generation", difference="d2"),
            NoveltyComparisonOut(title="", difference="d3"),
        ],
        similar,
    )
    assert [c["difference"] for c in kept] == ["d2"]
    # a list entry that really is written in pinyin is quoted as it is
    assert _comparisons_with_real_titles(
        [NoveltyComparisonOut(title=PINYIN, difference="d")], [{"title": PINYIN}]
    ) == [{"title": PINYIN, "difference": "d"}]


async def test_proposals_written_before_the_filter_do_not_list_pinyin_evidence(client):
    token = await register_and_login(client, email=f"pinyin-{uuid.uuid4().hex}@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    resp = await client.post("/api/projects", json={"name": "pinyin"}, headers=headers)
    assert resp.status_code == 201, resp.text
    async with get_sessionmaker()() as session:
        idea = Idea(
            project_id=uuid.UUID(resp.json()["id"]),
            title="Bridge or joint training?",
            depth="proposal",
            status="candidate",
            evidence=[
                {
                    "paper_id": None,
                    "title": PINYIN,
                    "url": "u0",
                    "why": "外部",
                    "source": "external",
                },
                {
                    "paper_id": None,
                    "title": "REALM",
                    "url": "u1",
                    "why": "外部",
                    "source": "external",
                },
                {
                    "paper_id": str(uuid.uuid4()),
                    "title": "库内论文",
                    "why": "依据",
                    "source": "library",
                },
            ],
        )
        session.add(idea)
        await session.commit()
        idea_id = idea.id

    detail = await client.get(f"/api/ideas/{idea_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert [item["title"] for item in detail.json()["evidence"]] == ["REALM", "库内论文"]
