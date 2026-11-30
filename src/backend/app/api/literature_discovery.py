"""Library-scoped literature discovery workspace API."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import current_active_user
from app.core.db import get_session
from app.core.lang import tr
from app.core.llm.router import get_llm_router
from app.core.queue import TaskQueue, get_task_queue
from app.core.redis import get_redis_dep
from app.models.library_direction import DirectionLibrary
from app.models.literature_discovery import (
    LiteratureOaCache,
    LiteratureSearchHit,
    LiteratureSearchRun,
    LiteratureSourceAttempt,
)
from app.models.user import User
from app.schemas.literature_discovery import (
    LiteratureDiscoveryScheduleRead,
    LiteratureDiscoveryScheduleUpdate,
    LiteratureSearchRequest,
    LiteratureTranslationBatchRequest,
    LiteratureTranslationRead,
    LiteratureTranslationRequest,
    OaCacheBatchRequest,
    OaCacheRead,
    PromoteHitsRequest,
    SearchHitPage,
    SearchHitRead,
    SearchRunDetail,
    SearchRunPage,
    SearchRunRead,
    SourceAttemptRead,
)
from app.services import libraries as libraries_service
from app.services.literature import discovery_runs, discovery_schedules, oa_cache, translations

router = APIRouter(tags=["literature-discovery"])
logger = logging.getLogger(__name__)


async def _library(session: AsyncSession, library_id: uuid.UUID) -> DirectionLibrary:
    library = await libraries_service.get_library(session, library_id)
    if library is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LIBRARY_NOT_FOUND")
    return library


def _detail(run: LiteratureSearchRun, attempts: list[LiteratureSourceAttempt]) -> SearchRunDetail:
    return SearchRunDetail(
        **SearchRunRead.model_validate(run).model_dump(),
        source_attempts=[SourceAttemptRead.model_validate(item) for item in attempts],
    )


@router.post(
    "/libraries/{library_id}/literature/runs",
    response_model=SearchRunDetail,
    status_code=status.HTTP_201_CREATED,
)
async def create_run(
    library_id: uuid.UUID,
    data: LiteratureSearchRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchRunDetail:
    library = await _library(session, library_id)
    run = await discovery_runs.create_discovery_run(
        session,
        library=library,
        data=data,
        created_by=user.id,
    )
    await session.commit()
    await session.refresh(run)
    attempts = await discovery_runs.list_source_attempts(session, run.id)
    return _detail(run, attempts)


@router.get(
    "/libraries/{library_id}/literature/schedule",
    response_model=LiteratureDiscoveryScheduleRead,
)
async def get_discovery_schedule(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LiteratureDiscoveryScheduleRead:
    library = await _library(session, library_id)
    schedule = await discovery_schedules.get_schedule(session, library.id)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LITERATURE_SCHEDULE_NOT_FOUND")
    return LiteratureDiscoveryScheduleRead.model_validate(schedule)


@router.put(
    "/libraries/{library_id}/literature/schedule",
    response_model=LiteratureDiscoveryScheduleRead,
)
async def set_discovery_schedule(
    library_id: uuid.UUID,
    data: LiteratureDiscoveryScheduleUpdate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LiteratureDiscoveryScheduleRead:
    library = await _library(session, library_id)
    try:
        schedule = await discovery_schedules.upsert_schedule(
            session, library=library, data=data, actor_id=user.id
        )
    except discovery_schedules.InvalidDiscoveryScheduleError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    return LiteratureDiscoveryScheduleRead.model_validate(schedule)


@router.delete(
    "/libraries/{library_id}/literature/schedule",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_discovery_schedule(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> None:
    library = await _library(session, library_id)
    schedule = await discovery_schedules.get_schedule(session, library.id)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LITERATURE_SCHEDULE_NOT_FOUND")
    await discovery_schedules.delete_schedule(session, schedule)


@router.post(
    "/libraries/{library_id}/literature/schedule/run",
    response_model=SearchRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_discovery_schedule(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    queue: TaskQueue = Depends(get_task_queue),
    user: User = Depends(current_active_user),
) -> SearchRunRead:
    library = await _library(session, library_id)
    schedule = await discovery_schedules.get_schedule(session, library.id)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LITERATURE_SCHEDULE_NOT_FOUND")
    try:
        run = await discovery_schedules.trigger_schedule_now(
            session,
            library=library,
            schedule=schedule,
            actor_id=user.id,
        )
    except discovery_schedules.DiscoveryScheduleRunConflictError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="LITERATURE_SCHEDULE_RUN_ACTIVE",
        ) from exc
    try:
        await queue.enqueue("run_literature_discovery", str(run.id))
    except Exception as exc:
        await discovery_schedules.record_dispatch_result(session, run_id=run.id, ok=False)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LITERATURE_SCHEDULE_QUEUE_UNAVAILABLE",
        ) from exc
    await discovery_schedules.record_dispatch_result(session, run_id=run.id, ok=True)
    return SearchRunRead.model_validate(run)


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/start",
    response_model=SearchRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_run(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    queue: TaskQueue = Depends(get_task_queue),
    user: User = Depends(current_active_user),
) -> SearchRunRead:
    """Queue a persisted run without changing its user-requested count."""
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    if run.status != "queued":
        raise HTTPException(status.HTTP_409_CONFLICT, detail="SEARCH_RUN_NOT_QUEUED")
    await queue.enqueue("run_literature_discovery", str(run.id))
    return SearchRunRead.model_validate(run)


@router.get("/libraries/{library_id}/literature/runs", response_model=SearchRunPage)
async def list_runs(
    library_id: uuid.UUID,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchRunPage:
    library = await _library(session, library_id)
    base = select(LiteratureSearchRun).where(LiteratureSearchRun.library_id == library.id)
    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0
    runs = list(
        (
            await session.execute(
                base.order_by(LiteratureSearchRun.created_at.desc())
                .offset((page - 1) * size)
                .limit(size)
            )
        )
        .scalars()
        .all()
    )
    return SearchRunPage(
        items=[SearchRunRead.model_validate(run) for run in runs],
        total=total,
        page=page,
        size=size,
    )


@router.get("/libraries/{library_id}/literature/runs/{run_id}", response_model=SearchRunDetail)
async def get_run(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchRunDetail:
    await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library_id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    attempts = list(
        (
            await session.execute(
                select(LiteratureSourceAttempt)
                .where(LiteratureSourceAttempt.run_id == run.id)
                .order_by(LiteratureSourceAttempt.source)
            )
        )
        .scalars()
        .all()
    )
    return _detail(run, attempts)


@router.get("/libraries/{library_id}/literature/runs/{run_id}/hits", response_model=SearchHitPage)
async def list_hits(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    q: str | None = Query(None, max_length=500),
    source: str | None = Query(None, max_length=64),
    hit_status: str | None = Query(
        None, alias="status", pattern="^(candidate|promoted|dismissed)$"
    ),
    year_from: int | None = Query(None, ge=1800, le=3000),
    year_to: int | None = Query(None, ge=1800, le=3000),
    sort: str = Query("relevance", pattern="^(relevance|novelty|impact|recent|title)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchHitPage:
    if year_from is not None and year_to is not None and year_from > year_to:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="YEAR_RANGE_INVALID",
        )
    await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library_id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    stmt = select(LiteratureSearchHit).where(LiteratureSearchHit.run_id == run.id)
    if source:
        stmt = stmt.where(LiteratureSearchHit.source == source.strip().lower())
    if hit_status:
        stmt = stmt.where(LiteratureSearchHit.status == hit_status)
    if year_from is not None:
        stmt = stmt.where(LiteratureSearchHit.year >= year_from)
    if year_to is not None:
        stmt = stmt.where(LiteratureSearchHit.year <= year_to)
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            LiteratureSearchHit.title.ilike(pattern)
            | LiteratureSearchHit.abstract.ilike(pattern)
            | LiteratureSearchHit.doi.ilike(pattern)
        )
    hits = list((await session.execute(stmt)).scalars().all())
    if sort == "title":
        hits.sort(key=lambda hit: (hit.title.casefold(), str(hit.id)))
    elif sort == "recent":
        hits.sort(key=lambda hit: (hit.created_at, str(hit.id)), reverse=True)
    else:
        score_key = {"relevance": "relevance", "novelty": "novelty", "impact": "impact"}[sort]
        hits.sort(
            key=lambda hit: (
                discovery_runs.score_value(hit, score_key),
                hit.created_at,
                str(hit.id),
            ),
            reverse=True,
        )
    total = len(hits)
    start = (page - 1) * size
    return SearchHitPage(
        items=[SearchHitRead.model_validate(hit) for hit in hits[start : start + size]],
        total=total,
        page=page,
        size=size,
        sort=sort,
    )


async def _translation_hit(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    hit_id: uuid.UUID,
) -> LiteratureSearchHit:
    hit = await session.scalar(
        select(LiteratureSearchHit).where(
            LiteratureSearchHit.id == hit_id,
            LiteratureSearchHit.run_id == run_id,
        )
    )
    if hit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_HIT_NOT_FOUND")
    return hit


async def _request_hit_translation(
    session: AsyncSession,
    queue: TaskQueue,
    *,
    hit: LiteratureSearchHit,
    target_language: str,
    model: str,
    requested_by: uuid.UUID,
) -> LiteratureTranslationRead:
    try:
        row, should_enqueue = await translations.request_translation(
            session,
            hit=hit,
            target_language=target_language,
            model=model,
            requested_by=requested_by,
        )
    except translations.InvalidTargetLanguageError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    if should_enqueue:
        try:
            await queue.enqueue("translate_literature_hit", str(row.id))
        except Exception:  # one failed queue dispatch must not abort a batch
            row = await translations.mark_dispatch_failed(session, row.id) or row
    return LiteratureTranslationRead.model_validate(row)


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/hits/{hit_id}/translation",
    response_model=LiteratureTranslationRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def translate_hit(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    hit_id: uuid.UUID,
    body: LiteratureTranslationRequest,
    session: AsyncSession = Depends(get_session),
    queue: TaskQueue = Depends(get_task_queue),
    user: User = Depends(current_active_user),
) -> LiteratureTranslationRead:
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    hit = await _translation_hit(session, run_id=run.id, hit_id=hit_id)
    model = await translations.model_version(get_llm_router())
    return await _request_hit_translation(
        session,
        queue,
        hit=hit,
        target_language=body.target_language,
        model=model,
        requested_by=user.id,
    )


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/translations",
    response_model=list[LiteratureTranslationRead],
    status_code=status.HTTP_202_ACCEPTED,
)
async def translate_hits(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    body: LiteratureTranslationBatchRequest,
    session: AsyncSession = Depends(get_session),
    queue: TaskQueue = Depends(get_task_queue),
    user: User = Depends(current_active_user),
) -> list[LiteratureTranslationRead]:
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    rows = list(
        (
            await session.execute(
                select(LiteratureSearchHit).where(
                    LiteratureSearchHit.run_id == run.id,
                    LiteratureSearchHit.id.in_(body.hit_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {row.id: row for row in rows}
    model = await translations.model_version(get_llm_router())
    output = []
    for hit_id in dict.fromkeys(body.hit_ids):
        hit = by_id.get(hit_id)
        if hit is None:
            continue
        output.append(
            await _request_hit_translation(
                session,
                queue,
                hit=hit,
                target_language=body.target_language,
                model=model,
                requested_by=user.id,
            )
        )
    return output


@router.get(
    "/libraries/{library_id}/literature/runs/{run_id}/hits/{hit_id}/translation",
    response_model=LiteratureTranslationRead,
)
async def get_hit_translation(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    hit_id: uuid.UUID,
    target_language: str = Query("zh-CN", min_length=2, max_length=32),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LiteratureTranslationRead:
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    hit = await _translation_hit(session, run_id=run.id, hit_id=hit_id)
    try:
        row = await translations.get_translation(
            session,
            hit_id=hit.id,
            target_language=target_language,
        )
    except translations.InvalidTargetLanguageError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LITERATURE_TRANSLATION_NOT_FOUND")
    return LiteratureTranslationRead.model_validate(row)


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/oa-cache",
    response_model=list[OaCacheRead],
    status_code=status.HTTP_202_ACCEPTED,
)
async def cache_oa_pdfs(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    body: OaCacheBatchRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[OaCacheRead]:
    """Cache OA PDFs for selected discovery candidates; this does not promote them."""
    await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library_id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    hits = list(
        (
            await session.execute(
                select(LiteratureSearchHit).where(
                    LiteratureSearchHit.run_id == run.id,
                    LiteratureSearchHit.id.in_(body.hit_ids),
                    LiteratureSearchHit.status == "candidate",
                )
            )
        )
        .scalars()
        .all()
    )
    cached = []
    for hit in hits:
        cached.append(await oa_cache.cache_hit_pdf(session, hit))
    await session.commit()
    return [OaCacheRead.model_validate(item) for item in cached]


@router.get(
    "/libraries/{library_id}/literature/runs/{run_id}/oa-cache",
    response_model=list[OaCacheRead],
)
async def list_oa_cache(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[OaCacheRead]:
    await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library_id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    rows = (
        (
            await session.execute(
                select(LiteratureOaCache)
                .join(LiteratureSearchHit, LiteratureSearchHit.id == LiteratureOaCache.hit_id)
                .where(LiteratureSearchHit.run_id == run.id)
                .order_by(LiteratureOaCache.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [OaCacheRead.model_validate(item) for item in rows]


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/promote",
    response_model=list[SearchHitRead],
    status_code=status.HTTP_201_CREATED,
)
async def promote_hits(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    body: PromoteHitsRequest,
    session: AsyncSession = Depends(get_session),
    redis=Depends(get_redis_dep),
    user: User = Depends(current_active_user),
) -> list[SearchHitRead]:
    """Promote candidates into the library, then launch the normal enrichment pipeline."""
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library_id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    from app.models.paper import Paper, new_paper
    from app.services.dedup import pool_dedup_key
    from app.services.libraries import (
        PROMOTABLE_ON_MANUAL_ADD,
        ensure_membership,
        find_pool_paper,
    )
    from app.services.literature.hit_reasons import hit_reason_view
    from app.services.paper_assets import create_or_reuse_asset, storage_path_for_blob
    from app.services.paper_enrich import SUMMARIZE_BATCH_MAX, launch_paper_enrichment

    hits = list(
        (
            await session.execute(
                select(LiteratureSearchHit).where(
                    LiteratureSearchHit.run_id == run.id,
                    LiteratureSearchHit.id.in_(body.hit_ids),
                    LiteratureSearchHit.status.in_(["candidate", "promoted"]),
                )
            )
        )
        .scalars()
        .all()
    )
    promoted: list[LiteratureSearchHit] = []
    task_inputs: list[tuple[uuid.UUID, bool]] = []
    for hit in hits:
        # Repeating a promotion request is safe, but it must not relaunch
        # enrichment or mutate an already-promoted paper a second time.
        if hit.status == "promoted":
            promoted.append(hit)
            continue
        paper = await session.get(Paper, hit.paper_id) if hit.paper_id else None
        if paper is None:
            dedup_key = pool_dedup_key(
                arxiv_id=hit.arxiv_id,
                doi=hit.doi,
                title=hit.title,
                year=hit.year,
                authors=hit.authors,
            )
            paper = await find_pool_paper(
                session, arxiv_id=hit.arxiv_id, doi=hit.doi, dedup_key=dedup_key
            )
            if paper is None:
                paper = new_paper(
                    source=hit.source,
                    dedup_key=dedup_key,
                    arxiv_id=hit.arxiv_id,
                    doi=hit.doi,
                    external_ids=hit.metadata_snapshot,
                    title=hit.title,
                    authors=hit.authors,
                    abstract=hit.abstract,
                    year=hit.year,
                    venue=hit.venue,
                    url=hit.url,
                )
                session.add(paper)
                await session.flush()
        scores = hit.scores if isinstance(hit.scores, dict) else {}
        # 收录理由用给人看的那几句（不是打分公式）；补全里的相关性打分会再写一遍
        reasons = hit_reason_view(
            scores,
            citation_count=hit.citation_count,
            year=hit.year,
            metadata=hit.metadata_snapshot,
        )["reasons"]
        rationale = tr("；", "; ").join(reasons) or None
        # 用户亲手挑进来的 = 人工纳入（included），与按 DOI / arXiv 手动添加同一口径。
        # 以前存成 candidate：候选是「任务找到、还没打分」的论文，论文列表和计数都不算，
        # 于是界面说「已加入 2 篇」，论文却哪儿都看不到。打分、解读照常由下面的补全做，
        # 分低也不会把它踢出去（score_added_paper_best_effort 不改 status）。
        membership, created = await ensure_membership(
            session,
            library_id=library.id,
            paper_id=paper.id,
            status="included",
            relevance_score=scores.get("relevance"),
            relevance_reason=rationale,
        )
        if not created and membership.status in PROMOTABLE_ON_MANUAL_ADD:
            membership.status = "included"
            membership.trash_reason = None
        cache = await session.scalar(
            select(LiteratureOaCache).where(LiteratureOaCache.hit_id == hit.id)
        )
        if cache is not None and cache.status == "ready" and cache.blob_id is not None:
            blob = await session.get(oa_cache.PdfBlob, cache.blob_id)
            if blob is not None:
                path = storage_path_for_blob(blob)
                if path.is_file():
                    content = await asyncio.to_thread(path.read_bytes)
                    identity = (
                        f"doi:{hit.doi.lower()}"
                        if hit.doi
                        else (f"arxiv:{hit.arxiv_id.lower()}" if hit.arxiv_id else None)
                    )
                    await create_or_reuse_asset(
                        session,
                        paper=paper,
                        library=library,
                        content=content,
                        user=user,
                        source="oa",
                        source_locator=cache.final_url or cache.source_url,
                        identity_key=identity,
                        identity_status="verified" if identity else "unverified",
                        sharing_scope="public",
                    )
        hit.paper_id = paper.id
        hit.status = "promoted"
        hit.promoted_at = datetime.now(UTC)
        promoted.append(hit)
        task_inputs.append((paper.id, True))
    await session.commit()
    for paper_id, _ in task_inputs:
        try:
            await launch_paper_enrichment(
                redis=redis,
                paper_id=paper_id,
                user_id=user.id,
                library_id=library.id,
                project_id=library.project_id,
                summarize=len(task_inputs) <= SUMMARIZE_BATCH_MAX,
            )
        except Exception:  # noqa: BLE001 - promotion remains durable if worker is unavailable
            logger.exception("failed to launch enrichment for promoted paper %s", paper_id)
    return [SearchHitRead.model_validate(item) for item in promoted]


@router.post(
    "/libraries/{library_id}/literature/runs/{run_id}/cancel", response_model=SearchRunRead
)
async def cancel_run(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchRunRead:
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    if run.status in {"queued", "running"}:
        run.status = "cancelled"
        run.completed_at = datetime.now(UTC)
        run.progress = {**(run.progress or {}), "phase": "cancelled"}
        await session.commit()
        await session.refresh(run)
    return SearchRunRead.model_validate(run)


@router.delete(
    "/libraries/{library_id}/literature/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_run(
    library_id: uuid.UUID,
    run_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> None:
    library = await _library(session, library_id)
    run = await discovery_runs.get_visible_run(session, library_id=library.id, run_id=run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="SEARCH_RUN_NOT_FOUND")
    await discovery_runs.delete_run(session, run)
    await session.commit()
