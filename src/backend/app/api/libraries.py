"""共享方向库路由（docs-dev/workspace-ia-redesign.md §2/§5/§6/§7）。

单用户本地应用（#842）：每个库都是这个人的，端点只要求登录、库存在。
集合级写/管理入口（ingest、论文管理、概念补建、全文索引重建等）本文件都有库作用域
版本（独立库靠它们获得同等能力）；同名的 project 作用域端点仍在 papers/wiki/concepts
路由里。
个人文献库路由在 ``app/api/library.py``（/me/library），勿混淆。
"""

import json
import logging
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import current_active_user
from app.api.chat_stream import chat_stream_response
from app.core.db import get_session
from app.core.llm.errors import classify as classify_llm_error
from app.core.llm.router import get_llm_router
from app.core.queue import TaskQueue, get_task_queue
from app.core.redis import get_redis_dep
from app.models.library_direction import DirectionLibrary, LibraryPaper
from app.models.project import Project
from app.models.user import User
from app.schemas.graph import GraphResponse, UnconnectedConceptPair
from app.schemas.ingest import (
    DigestGenerateRead,
    IngestRequest,
    IngestStateRead,
    SummaryRetryRead,
)
from app.schemas.libraries import (
    ComparisonRequest,
    ComparisonTableRead,
    DirectionLibraryDetail,
    DirectionLibrarySummary,
    DirectionLibraryUpdate,
    DuplicateCandidateGroup,
    LibraryBudgetRead,
    LibraryCreate,
    LibraryDigestRead,
    LibraryDigestSummary,
    LibraryGapEntryRead,
    LibraryGapPairRead,
    LibraryGapsRead,
    LibraryQaRequest,
    LibraryQaResponse,
    MethodCardRead,
    MethodSearchResponse,
    PaperMergeRequest,
    PaperMergeResult,
    StatementInterviewQuestion,
    StatementInterviewRequest,
    StatementInterviewResponse,
)
from app.schemas.note import NotebookPage, NoteWithPaper
from app.schemas.paper import (
    ConceptRead,
    ConceptRelinkResult,
    ExtractionBackfillRead,
    PaperBatchIds,
    PaperChatRequest,
    PaperDetail,
    PaperListPage,
    PaperManualBatchCreate,
    PaperManualBatchTaskRead,
    PaperManualCreate,
    PaperRead,
    ScoredConcept,
    ScoredPaper,
    SearchResponse,
    TagRead,
)
from app.schemas.voyage import VoyageRead
from app.services import chunks as chunks_service
from app.services import citations as citations_service
from app.services import comparison as comparison_service
from app.services import concept_fuels as concept_fuels_service
from app.services import concepts as concepts_service
from app.services import gap_ledger as gap_ledger_service
from app.services import graph as graph_service
from app.services import ingest as ingest_service
from app.services import libraries as libraries_service
from app.services import library_chat as library_chat_service
from app.services import library_rag as library_rag_service
from app.services import method_index as method_index_service
from app.services import notes as notes_service
from app.services import paper_enrich as paper_enrich_service
from app.services import paper_import as paper_import_service
from app.services import paper_merge as paper_merge_service
from app.services import papers as papers_service
from app.services import research_digest as research_digest_service
from app.services import statement_interview as interview
from app.services import zotero_import as zotero_import_service
from app.services.embedding import embed_query
from app.services.literature.arxiv import ArxivRateLimitedError
from app.services.wiki_export import build_obsidian_zip_for_libraries

router = APIRouter(tags=["libraries"])

logger = logging.getLogger(__name__)

_HEARTBEAT_SECONDS = 15.0


async def _paper_detail(
    session: AsyncSession, view: papers_service.PaperView, user_id: uuid.UUID
) -> PaperDetail:
    extras = await papers_service.paper_extras_map(
        session,
        paper_ids=[view.id],
        user_id=user_id,
        library_ids=[view.library_id] if view.library_id is not None else None,
    )
    return PaperDetail.model_validate(view).model_copy(update=extras[view.id])


async def _get_library(session: AsyncSession, library_id: uuid.UUID) -> DirectionLibrary:
    library = await libraries_service.get_library(session, library_id)
    if library is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LIBRARY_NOT_FOUND")
    return library


async def _reads_with_extras(
    session: AsyncSession, papers: list, user_id: uuid.UUID, *, library_id: uuid.UUID
) -> list[PaperRead]:
    """ORM → schema，回填 tags/my_tags/starred/reading_status/note_count（个人维度，全员可用）。

    库标签只取本库那些（library_id）：一篇论文可能同时在多个库，不限定会串台。
    """
    extras = await papers_service.paper_extras_map(
        session, paper_ids=[p.id for p in papers], user_id=user_id, library_ids=[library_id]
    )
    return [PaperRead.model_validate(p).model_copy(update=extras[p.id]) for p in papers]


@router.get("/libraries", response_model=list[DirectionLibrarySummary])
async def list_libraries(
    session: AsyncSession = Depends(get_session),
    _user: User = Depends(current_active_user),
) -> list[DirectionLibrarySummary]:
    """全部方向库。"""
    rows = await libraries_service.list_libraries_overview(session)
    return [DirectionLibrarySummary(**row) for row in rows]


def _require_known_discipline(discipline: str | None) -> None:
    """学科名必须对应一个真的已装学科包。

    存一个匹配不到任何 schema 的名字，表现是「选了学科但抽取口径没变」——
    看起来生效了，其实静默无效。建库与改库共用这一个判据，免得两条路
    各校验各的，从其中一条溜进去一个装不上的名字。
    """
    if not discipline:
        return
    from app.services.discipline_packs import known_disciplines

    available = known_disciplines()
    if discipline not in available:
        installed = ", ".join(sorted(available)) or "无"
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"UNKNOWN_DISCIPLINE: {discipline}（已装：{installed}）",
        )


@router.post(
    "/libraries", response_model=DirectionLibraryDetail, status_code=status.HTTP_201_CREATED
)
async def create_library(
    data: LibraryCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> DirectionLibraryDetail:
    """新建方向文献库：即刻可用，不属于任何课题。"""
    _require_known_discipline(data.discipline)
    library = await libraries_service.create_library(
        session,
        name=data.name,
        statement=data.statement,
        rubric=data.rubric,
        anchors=data.anchors,
        cadence=data.cadence,
        keywords=data.keywords,
        monthly_budget=data.monthly_budget,
        discipline=data.discipline,
        created_by=user.id,
    )
    await session.commit()
    row = await libraries_service.library_overview(session, library=library)
    return DirectionLibraryDetail(**row)


@router.post("/libraries/statement-interview", response_model=StatementInterviewResponse)
async def statement_interview(
    data: StatementInterviewRequest,
    user: User = Depends(current_active_user),
) -> StatementInterviewResponse:
    """结构化访谈产出文献库的方向描述：问四个环节，每题给几个可勾选的候选。

    为什么不让人自己写：statement 同时决定粗排挑哪些论文、以及 LLM 怎么打分，写含糊了
    后果很实在——生产上 12 个库全是 3~31 字符的标签，其中一个只有三个字母，导致向量
    排在最前的是与方向完全无关的论文。写作提示解决不了这个问题，得改成引导式产出。

    无状态：前端每次把已答内容全量带回来。答满四个环节后本接口直接返回写好的英文描述。
    """
    answers = [
        interview.Answer(stage=a.stage, selected=list(a.selected), custom=a.custom)
        for a in data.answers
    ]
    llm = get_llm_router()
    total = len(interview.STAGE_KEYS)
    question = await interview.ask(topic=data.topic, answers=answers, llm=llm, user_id=user.id)
    if question is not None:
        return StatementInterviewResponse(
            done=False,
            step=interview.STAGE_KEYS.index(question.stage) + 1,
            total=total,
            question=StatementInterviewQuestion(
                stage=question.stage,
                title=question.title,
                hint=question.hint,
                question=question.question,
                options=question.options,
            ),
        )
    statement = await interview.compose(topic=data.topic, answers=answers, llm=llm, user_id=user.id)
    return StatementInterviewResponse(done=True, step=total, total=total, statement=statement)


@router.get("/libraries/{library_id}", response_model=DirectionLibraryDetail)
async def get_library(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> DirectionLibraryDetail:
    library = await _get_library(session, library_id)
    row = await libraries_service.library_overview(session, library=library)
    return DirectionLibraryDetail(**row)


@router.get("/libraries/{library_id}/digests", response_model=list[LibraryDigestSummary])
async def list_library_digests(
    library_id: uuid.UUID,
    limit: int = Query(default=30, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[LibraryDigestSummary]:
    """按日期倒序列出文献库每日简报；正文由详情端点按需读取。"""
    library = await _get_library(session, library_id)
    rows = await research_digest_service.list_digest_summaries(
        session, library_id=library.id, limit=limit
    )
    return [LibraryDigestSummary(**row) for row in rows]


@router.post(
    "/libraries/{library_id}/digests/generate",
    response_model=DigestGenerateRead,
    status_code=status.HTTP_201_CREATED,
)
async def generate_library_digest(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    queue: TaskQueue = Depends(get_task_queue),
) -> DigestGenerateRead:
    """生成今日简报：有今日更新则直接生成，否则先执行一次增量同步。"""
    library = await _get_library(session, library_id)
    project = (
        await session.get(Project, library.project_id) if library.project_id is not None else None
    )
    try:
        run, strategy, paper_count = await ingest_service.create_digest_voyage(
            session,
            library=library,
            project=project,
            created_by=user.id,
        )
    except ingest_service.IngestConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="INGEST_ALREADY_RUNNING") from e
    await queue.enqueue("run_voyage", str(run.id))
    return DigestGenerateRead(
        voyage_id=run.id,
        strategy=strategy,
        paper_count=paper_count,
    )


@router.get("/libraries/{library_id}/digests/{digest_id}", response_model=LibraryDigestRead)
async def get_library_digest(
    library_id: uuid.UUID,
    digest_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LibraryDigestRead:
    """读取一份每日简报及该次同步形成的滚动趋势快照。"""
    library = await _get_library(session, library_id)
    digest = await research_digest_service.get_digest(
        session, library_id=library.id, digest_id=digest_id
    )
    if digest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LIBRARY_DIGEST_NOT_FOUND")
    return LibraryDigestRead.model_validate(digest)


@router.patch("/libraries/{library_id}", response_model=DirectionLibraryDetail)
async def update_library(
    library_id: uuid.UUID,
    data: DirectionLibraryUpdate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> DirectionLibraryDetail:
    """编辑库定义：name/monthly_budget、学科口径（discipline，决定本库论文按哪套
    抽取 schema 走）与收录配置（statement/cadence/rubric/anchors/keywords/goals/
    scope/questions）。

    P8a：收录配置写入 library.definition（ingest 唯一权威源），不再写回起源课题。
    """
    library = await _get_library(session, library_id)
    fields = data.model_dump(exclude_unset=True)
    _require_known_discipline(fields.get("discipline"))
    if fields:
        library = await libraries_service.update_library(session, library=library, fields=fields)
    row = await libraries_service.library_overview(session, library=library)
    return DirectionLibraryDetail(**row)


@router.delete("/libraries/{library_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_library(
    library_id: uuid.UUID,
    force: bool = Query(default=False),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> None:
    """删库。论文内容池行不动，库内论文行/概念一并清除。

    仍有课题关联时默认拒绝（409 LIBRARY_HAS_TOPICS），带 ``?force=true`` 才会
    一并解除关联（不影响课题本身，课题只是失去这条语料来源）。
    """
    library = await _get_library(session, library_id)
    try:
        await libraries_service.delete_library(session, library=library, force=force)
    except libraries_service.LibraryHasTopicsError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="LIBRARY_HAS_TOPICS") from e


@router.get("/libraries/{library_id}/budget", response_model=LibraryBudgetRead)
async def get_library_budget(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LibraryBudgetRead:
    """本月用量（可管理者）：库侧 LLM 调用（打分/编译/概念定义/向量化）的聚合。

    #734 起纯展示：monthly_budget 只是参考上限，exhausted 也只是「用量超过了
    参考上限」的提示——不再有任何任务因此被拒绝或暂停。
    """
    library = await _get_library(session, library_id)
    usage = await ingest_service.monthly_library_usage(session, library.id)
    budget = library.monthly_budget
    used = int(usage["total_tokens"])
    return LibraryBudgetRead(
        month=usage["month"],
        monthly_budget=budget,
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        used_tokens=used,
        remaining_tokens=None if not budget else max(0, int(budget) - used),
        exhausted=bool(budget) and used >= int(budget),
    )


@router.post(
    "/libraries/{library_id}/ingest/run",
    response_model=VoyageRead,
    status_code=status.HTTP_201_CREATED,
)
async def start_library_ingest(
    library_id: uuid.UUID,
    data: IngestRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    queue: TaskQueue = Depends(get_task_queue),
) -> VoyageRead:
    """对某个方向库直接触发抓取（P9a）：可管理者（创建者 ∪ 无主库）皆可。

    独立建的库（project_id 为空）由此入口驱动 ingest；起源课题的隐式库同时
    带上 project 以兼容活动流/鉴权。互斥以库为准。
    """
    library = await _get_library(session, library_id)
    project = (
        await session.get(Project, library.project_id) if library.project_id is not None else None
    )
    try:
        run = await ingest_service.create_ingest_voyage(
            session,
            library=library,
            project=project,
            mode=data.mode,
            knobs=data.knobs,
            query_terms=data.query_terms,
            time_range=data.time_range,
            created_by=user.id,
        )
    except ingest_service.IngestConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="INGEST_ALREADY_RUNNING") from e
    await queue.enqueue("run_voyage", str(run.id))
    return VoyageRead.model_validate(run)


@router.post("/libraries/{library_id}/summaries/retry-failed", response_model=SummaryRetryRead)
async def retry_failed_summaries(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    queue: TaskQueue = Depends(get_task_queue),
) -> SummaryRetryRead:
    """把没写成的解读补上：给全文已取、解读没写成的论文再写一次（只跑写解读和
    概念/索引两步，不重新检索）。

    没有要补的：200，``voyage_id`` 为空，什么都不启动。库里有收集任务（或上一次
    补写）还在跑：409 INGEST_ALREADY_RUNNING。
    """
    library = await _get_library(session, library_id)
    try:
        run = await ingest_service.create_summary_retry_voyage(
            session, library=library, created_by=user.id
        )
    except ingest_service.IngestConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="INGEST_ALREADY_RUNNING") from e
    if run is None:
        return SummaryRetryRead(voyage_id=None, pending=0)
    await queue.enqueue("run_voyage", str(run.id))
    pending = len(run.checkpoint["params"]["paper_ids"])
    return SummaryRetryRead(voyage_id=run.id, pending=pending)


@router.get("/libraries/{library_id}/papers", response_model=PaperListPage)
async def list_library_papers(
    library_id: uuid.UUID,
    status_filter: str | None = Query(default="library", alias="status"),
    q: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    my_tag: str | None = Query(default=None, description="按我的个人标签过滤"),
    starred: bool | None = Query(default=None),
    reading_status: str | None = Query(default=None, pattern="^(unread|reading|read)$"),
    author: str | None = Query(default=None),
    affiliation: str | None = Query(default=None),
    published_from: datetime | None = Query(default=None),
    published_to: datetime | None = Query(default=None),
    created_from: datetime | None = Query(default=None),
    created_to: datetime | None = Query(default=None),
    daily_only: bool = Query(default=False, description="只看从每日论文池自动收录的"),
    last_sync_only: bool = Query(
        default=False,
        description="只看最近一次同步新增的（没同步过则返回空；「最新收录」视图用）",
    ),
    # 与 papers_service.PAPER_SORTS 同一组：以前只放行两种，「最新收录」排序被 422 挡掉
    sort: str = Query(default="relevance", pattern="^(relevance|-?published_at|-?created_at)$"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> PaperListPage:
    """库内论文（分页/检索/排序/过滤）。缺省只列相关性达标的（status=library 组别名）。

    过滤参数与课题论文列表一致（星标/阅读状态/标签/作者/机构/发表与入库时间）；
    ``status=excluded`` 取该库回收站。P9e 起标签是库作用域，独立库同样可用。
    """
    library = await _get_library(session, library_id)
    items, total = await papers_service.list_papers(
        session,
        library_id=library.id,
        project_id=library.project_id,
        status=status_filter,
        q=q,
        tag=tag,
        my_tag=my_tag,
        starred=starred,
        reading_status=reading_status,
        author=author,
        affiliation=affiliation,
        published_from=published_from,
        published_to=published_to,
        created_from=created_from,
        created_to=created_to,
        daily_only=daily_only,
        last_sync_only=last_sync_only,
        user_id=user.id,
        sort=sort,
        page=page,
        size=size,
    )
    return PaperListPage(
        items=await _reads_with_extras(session, list(items), user.id, library_id=library.id),
        total=total,
        page=page,
        size=size,
    )


@router.get("/libraries/{library_id}/papers/{paper_id}", response_model=PaperDetail)
async def get_library_paper(
    library_id: uuid.UUID,
    paper_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> PaperDetail:
    """取某篇论文在**指定库**的成员行详情（库工作台单篇详情，含独立库）。

    精确锁定 (library_id, paper_id)：相关度/状态/wiki 都是本库那份成员行，不做
    跨库归并（对照 :func:`papers_service.get_paper_for_user` 的确定性归并）。库不含
    该论文 → 404。读端点按库可见性可读（同本文件其它读端点）。
    """
    library = await _get_library(session, library_id)
    view = await papers_service.get_library_paper_view(
        session,
        library_id=library.id,
        project_id=library.project_id,
        paper_id=paper_id,
        with_concepts=True,
    )
    if view is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PAPER_NOT_FOUND")
    return await _paper_detail(session, view, user.id)


async def _managed_library_paper_view(
    session: AsyncSession,
    *,
    library_id: uuid.UUID,
    paper_id: uuid.UUID,
    user: User,
    with_concepts: bool = False,
) -> papers_service.PaperView:
    """可管理者精确锁定本库那份成员行（回收站召回/彻底删除用；不跨库归并）。"""
    library = await _get_library(session, library_id)
    view = await papers_service.get_library_paper_view(
        session,
        library_id=library.id,
        project_id=library.project_id,
        paper_id=paper_id,
        with_concepts=with_concepts,
    )
    if view is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PAPER_NOT_FOUND")
    return view


@router.post("/libraries/{library_id}/papers/{paper_id}/restore", response_model=PaperDetail)
async def restore_library_paper(
    library_id: uuid.UUID,
    paper_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> PaperDetail:
    """从**指定库**的回收站召回该篇（精确锁定本库成员行，不跨库归并）。"""
    view = await _managed_library_paper_view(
        session, library_id=library_id, paper_id=paper_id, user=user, with_concepts=True
    )
    view = await papers_service.restore_paper(session, view)
    return await _paper_detail(session, view, user.id)


@router.delete("/libraries/{library_id}/papers/{paper_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_library_paper(
    library_id: uuid.UUID,
    paper_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> None:
    """从**指定库**彻底删除该篇（只删本库成员行，内容池论文/文件/笔记保留）。"""
    view = await _managed_library_paper_view(
        session, library_id=library_id, paper_id=paper_id, user=user
    )
    await papers_service.delete_paper(session, view)


@router.get("/libraries/{library_id}/concepts", response_model=list[ConceptRead])
async def list_library_concepts(
    library_id: uuid.UUID,
    category: str | None = Query(default=None),
    q: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[ConceptRead]:
    library = await _get_library(session, library_id)
    rows = await concepts_service.list_concepts(
        session, library_ids=[library.id], category=category, q=q
    )
    return [
        ConceptRead(
            id=concept.id,
            project_id=library.project_id,
            library_id=library.id,
            name=concept.name,
            category=concept.category,
            definition=concept.definition,
            paper_count=count,
        )
        for concept, count in rows
    ]


@router.get("/libraries/{library_id}/methods", response_model=list[MethodCardRead])
async def list_library_methods(
    library_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[MethodCardRead]:
    """方法库列表（#663）：库内已抽出方法卡的论文，按入库时间倒序。"""
    library = await _get_library(session, library_id)
    cards = await method_index_service.list_methods(session, library.id, limit=limit)
    return [MethodCardRead.model_validate(card) for card in cards]


@router.get("/libraries/{library_id}/methods/search", response_model=MethodSearchResponse)
async def search_library_methods(
    library_id: uuid.UUID,
    q: str = Query(min_length=1),
    mode: str = Query(default="same_purpose", pattern="^(same_purpose|different_mechanism)$"),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> MethodSearchResponse:
    """方法检索（#663）：same_purpose 找同类做法；different_mechanism 找「目的相近、
    机制不同」的类比做法。嵌入不可用时降级关键词匹配，mode_used 如实上报。"""
    library = await _get_library(session, library_id)
    items, mode_used = await method_index_service.search_methods(
        session, library.id, q, mode=mode, limit=limit, user_id=user.id
    )
    return MethodSearchResponse(
        items=[MethodCardRead.model_validate(card) for card in items],
        mode=mode,
        mode_used=mode_used,
    )


@router.get("/libraries/{library_id}/gaps", response_model=LibraryGapsRead)
async def list_library_gaps(
    library_id: uuid.UUID,
    kind: str | None = Query(
        default=None,
        pattern="^(gap|contradiction|uncertainty|negative_result|limitation)$",
    ),
    top: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LibraryGapsRead:
    """库级缺口与负结果台账（#665）：聚合库内论文的 gaps@1 抽取产物。

    没抽过就是空列表不是
    404——前端「研究缺口」页据此显示「还没有条目」。矛盾对是启发式配对
    （heuristic 恒 True），语义见 services/gap_ledger.py。
    """
    library = await _get_library(session, library_id)
    entries = await gap_ledger_service.library_gaps(session, library.id, kind=kind, top=top)
    pairs = gap_ledger_service.find_contradiction_pairs(entries)

    def _read(entry: gap_ledger_service.GapEntry) -> LibraryGapEntryRead:
        return LibraryGapEntryRead.model_validate(entry)

    return LibraryGapsRead(
        entries=[_read(e) for e in entries],
        pairs=[
            LibraryGapPairRead(
                a=_read(pair["a"]),
                b=_read(pair["b"]),
                shared_terms=pair["shared_terms"],
                heuristic=pair["heuristic"],
            )
            for pair in pairs
        ],
    )


@router.post("/libraries/{library_id}/comparison", response_model=ComparisonTableRead)
async def build_library_comparison(
    library_id: uuid.UUID,
    data: ComparisonRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ComparisonTableRead:
    """论文对比表（#669）：行 = skeleton/method 抽取字段，列 = 所选论文（2..10 篇）。

    纯读存量抽取产物，零 LLM（见 services/comparison.py）。POST 而非 GET 是因为
    paper_ids 列表进 URL 会顶到长度上限，且本端点无副作用、无需缓存。
    条数越界由 body 校验挡（422）；所选论文不属本库按 404——与库不可见同一
    口径，不泄漏内容池里该论文是否存在。
    """
    library = await _get_library(session, library_id)
    try:
        table = await comparison_service.build_comparison(session, library.id, data.paper_ids)
    except comparison_service.PaperNotInLibraryError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="PAPER_NOT_FOUND") from exc
    except ValueError as exc:
        # body 校验已挡 >10；这里兜底服务层帽子（防未来有内部调用绕开校验）
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="TOO_MANY_PAPERS") from exc
    return ComparisonTableRead.model_validate(table, from_attributes=True)


@router.get("/libraries/{library_id}/search", response_model=SearchResponse)
async def search_library(
    library_id: uuid.UUID,
    q: str = Query(min_length=1),
    mode: str = Query(default="keyword", pattern="^(keyword|semantic)$"),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> SearchResponse:
    """库内检索（关键词/语义）。语义模式的 embed/rerank 记个人账（无课题上下文）。"""
    library = await _get_library(session, library_id)

    mode_used = "keyword"
    reranked = False
    paper_rows: list = []
    if mode == "semantic":
        try:
            vector, space = await embed_query(session, q, user_id=user.id)
            candidates = await papers_service.semantic_search_papers(
                session,
                library_id=library.id,
                project_id=library.project_id,
                query_vector=vector,
                space=space,
                limit=max(papers_service.RERANK_CANDIDATES, limit),
            )
            mode_used = "semantic"
            paper_rows, reranked = await papers_service.rerank_paper_rows(
                get_llm_router(), query=q, rows=candidates, limit=limit, user_id=user.id
            )
        except NotImplementedError:
            mode_used = "keyword"  # embedding 路由的 provider 不支持 → 回退
    if mode_used == "keyword":
        paper_rows = await papers_service.keyword_search_papers(
            session,
            library_id=library.id,
            project_id=library.project_id,
            q=q,
            limit=limit,
            user_id=user.id,
        )
    concept_rows = await papers_service.keyword_search_concepts(
        session, library_id=library.id, q=q, limit=limit
    )

    concepts = []
    for concept, score in concept_rows:
        count = await concepts_service.paper_count_of(
            session, concept.id, library_ids=[library.id]
        )
        concepts.append(
            ScoredConcept(
                id=concept.id,
                project_id=library.project_id,
                library_id=library.id,
                name=concept.name,
                category=concept.category,
                definition=concept.definition,
                paper_count=count,
                score=score,
            )
        )
    extras = await papers_service.paper_extras_map(
        session, paper_ids=[p.id for p, _ in paper_rows], user_id=user.id, library_ids=[library.id]
    )
    papers = [
        ScoredPaper(**(PaperRead.model_validate(p).model_dump() | extras[p.id]), score=s)
        for p, s in paper_rows
    ]
    return SearchResponse(papers=papers, concepts=concepts, mode_used=mode_used, reranked=reranked)


@router.get("/libraries/{library_id}/export/citations")
async def export_library_citations(
    library_id: uuid.UUID,
    format_: str = Query(default="bibtex", alias="format", pattern="^(bibtex|csl-json)$"),
    ids: str | None = Query(default=None, description="逗号分隔的论文 id（多选导出）"),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> Response:
    """库作用域引用导出：BibTeX / CSL-JSON（独立方向库也可用；读端点按库可见性可读）。

    不传 ids 导出全库在库论文（缺省 status in compiled/included）；ids 指定时按 id
    精确导出（多选导出），非成员/回收站（excluded）不含。
    """
    library = await _get_library(session, library_id)
    paper_ids: list[uuid.UUID] | None = None
    if ids:
        try:
            paper_ids = [uuid.UUID(x) for x in ids.split(",") if x.strip()]
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="INVALID_IDS") from e
    papers = await citations_service.papers_for_library_export(
        session,
        library_id=library.id,
        user_id=user.id,
        paper_ids=paper_ids,
    )
    if format_ == "bibtex":
        return Response(
            content=citations_service.build_bibtex(papers),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="polaris-library-citations.bib"'},
        )
    return Response(
        content=json.dumps(citations_service.build_csl_json(papers), ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="polaris-library-citations.json"'},
    )


@router.get("/libraries/{library_id}/export/obsidian")
async def export_library_obsidian(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> Response:
    """库作用域 Obsidian 笔记库导出（zip；独立方向库也可用；读端点按库可见性可读）。

    语料 = 本库在库论文（compiled/included）+ 本库概念；笔记只含请求者本人的。
    与课题版同一套 vault 结构，只是范围换成单个库。
    """
    library = await _get_library(session, library_id)
    content = await build_obsidian_zip_for_libraries(
        session, library_ids=[library.id], title=library.name, user_id=user.id
    )
    return Response(
        content=content,
        media_type="application/zip",
        # 文件名固定 ASCII：库名多为中文，放进 Content-Disposition 会撞 latin-1 头编码
        headers={"Content-Disposition": 'attachment; filename="polaris-library-wiki.zip"'},
    )


# ---- P9d 库级论文管理 / ingest 状态 / 图谱 / 对话 / 笔记（库工作台，含独立库） ----
#
# 说明：单篇写操作（改状态/软删召回/彻底删/重编译/标签）仍走 papers 路由的
# paper 级端点（经库可见性解析库内论文行，可管理者=创建者 ∪ 无主库）；本节只补
# 「集合级」库端点——课题版按 project 作用域，独立库靠这些端点获得同等管理能力。


@router.post(
    "/libraries/{library_id}/papers",
    response_model=PaperDetail,
    status_code=status.HTTP_201_CREATED,
)
async def add_library_paper_manually(
    library_id: uuid.UUID,
    data: PaperManualCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    redis: Redis = Depends(get_redis_dep),
) -> Any:
    """手动把一篇文献加进该库：arxiv_id / doi / bibtex 三选一（可管理者）。

    同步只建元数据行；下载/抽取/向量化/打分由后台任务完成，响应回传 task_id。
    """
    library = await _get_library(session, library_id)
    try:
        result = await paper_import_service.add_manual_paper_to_library(
            session,
            library=library,
            arxiv_id=data.arxiv_id,
            doi=data.doi,
            corpus_id=data.corpus_id,
            bibtex=data.bibtex,
            pmid=data.pmid,
            project_id=library.project_id,
        )
    except paper_import_service.DuplicatePaperError as e:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "PAPER_EXISTS", "paper_id": str(e.paper_id)},
        )
    except ArxivRateLimitedError as e:
        # 上游限流不是我们的故障，但用户看到的必须是「稍后再试」而不是
        # 「Internal Server Error」——后者既没说发生了什么，也没说要不要重试。
        # 元数据在 paper_import 里已经先试过 OpenAlex 兜底，走到这里说明两边都不行。
        logger.warning("manual add hit upstream rate limit: %s", e)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="UPSTREAM_RATE_LIMITED"
        ) from e
    except paper_import_service.ParseFailedError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"PARSE_FAILED: {e.localized()}"
        ) from e
    paper_id, user_id, project_id = result.paper.id, user.id, library.project_id
    task_id: str | None = None
    already_done = await paper_enrich_service.paper_processing_complete(
        session, result.paper, library_id=library.id
    )
    if result.created or not already_done:
        task_id = await paper_enrich_service.launch_paper_enrichment(
            redis=redis,
            paper_id=paper_id,
            user_id=user_id,
            library_id=library.id,
            project_id=project_id,
        )
    view = await papers_service.get_library_paper_view(
        session,
        library_id=library.id,
        project_id=project_id,
        paper_id=paper_id,
        with_concepts=True,
    )
    detail = await _paper_detail(session, view, user_id)
    return detail.model_copy(update={"task_id": task_id})


@router.post(
    "/libraries/{library_id}/paper-imports/batch",
    response_model=PaperManualBatchTaskRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def add_library_papers_manually_batch(
    library_id: uuid.UUID,
    data: PaperManualBatchCreate,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    redis: Redis = Depends(get_redis_dep),
) -> PaperManualBatchTaskRead:
    """批量添加 1–50 篇文献到指定库；逐项结果通过 paper-task SSE 返回。"""
    library = await _get_library(session, library_id)
    task_id = await paper_enrich_service.launch_paper_batch_import(
        redis=redis,
        items=[item.model_dump() for item in data.items],
        library_id=library.id,
        user_id=user.id,
        project_id=library.project_id,
    )
    if task_id is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="TASK_SERVICE_UNAVAILABLE")
    return PaperManualBatchTaskRead(task_id=task_id, total=len(data.items))


# ---- Zotero 库导入（#638） ----

#: 一次导入的 .bib 条数上限。批量手动添加限 50 是「人肉粘贴」的量级；Zotero 是
#: 整库搬迁，放宽到 500，再大的库建议按分类分批导出。
MAX_ZOTERO_ENTRIES = 500
MAX_ZOTERO_BIB_BYTES = 20 * 1024 * 1024
MAX_ZOTERO_ZIP_BYTES = 500 * 1024 * 1024
#: 任务归属 key 的 TTL 与 worker 任务超时对齐（4h）：导完之前 SSE 鉴权不能先过期。
ZOTERO_TASK_OWNER_TTL_SECONDS = 4 * 3600


@router.post(
    "/libraries/{library_id}/import/zotero",
    response_model=PaperManualBatchTaskRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def import_library_zotero(
    library_id: uuid.UUID,
    bib: UploadFile = File(...),
    attachments: UploadFile | None = File(None),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    redis: Redis = Depends(get_redis_dep),
    queue: TaskQueue = Depends(get_task_queue),
) -> PaperManualBatchTaskRead:
    """从 Zotero 导出的 .bib（可选附件 zip）批量导入本库（可管理者）。

    同步阶段只解析计数 + 把上传暂存到共享数据卷（api/worker 同挂），逐条建行、
    三级去重、挂附件、后台补全都在 zotero_import 任务里做；进度与结果走
    /paper-tasks/{task_id}/events（与批量手动添加同一事件口径）。
    """
    library = await _get_library(session, library_id)
    raw = await bib.read(MAX_ZOTERO_BIB_BYTES + 1)
    if len(raw) > MAX_ZOTERO_BIB_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="ZOTERO_BIB_TOO_LARGE")
    try:
        # 同步解析一遍是为了当场把「文件根本不是 bib」顶回去并给出条数；worker 侧
        # 会从暂存文件重新解析（任务参数只传路径，跨进程不传大对象）。
        entries = zotero_import_service.parse_zotero_bib(raw.decode("utf-8-sig", errors="replace"))
    except paper_import_service.ParseFailedError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"PARSE_FAILED: {e}"
        ) from e
    if len(entries) > MAX_ZOTERO_ENTRIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="ZOTERO_TOO_MANY_ENTRIES")

    task_id = uuid.uuid4().hex
    try:
        await redis.setex(
            paper_enrich_service.paper_task_owner_key(task_id),
            ZOTERO_TASK_OWNER_TTL_SECONDS,
            str(user.id),
        )
    except Exception as e:  # noqa: BLE001 — redis 不可达时任务进度无从追踪，直接拒绝
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="TASK_SERVICE_UNAVAILABLE"
        ) from e

    from app.core.config import get_settings

    staged = Path(get_settings().data_dir) / "zotero_imports" / task_id
    staged.mkdir(parents=True, exist_ok=True)
    bib_path = staged / "library.bib"
    bib_path.write_bytes(raw)
    zip_path: Path | None = None
    if attachments is not None and attachments.filename:
        zip_path = staged / "attachments.zip"
        size = 0
        with zip_path.open("wb") as out:
            # 附件包可能有几百 MB，分块落盘而不是整包进内存；超限当场清掉暂存目录
            while chunk := await attachments.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ZOTERO_ZIP_BYTES:
                    shutil.rmtree(staged, ignore_errors=True)
                    raise HTTPException(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="ZOTERO_ZIP_TOO_LARGE",
                    )
                out.write(chunk)
    await queue.enqueue(
        "zotero_import",
        task_id=task_id,
        bib_path=str(bib_path),
        zip_path=str(zip_path) if zip_path else None,
        library_id=str(library.id),
        user_id=str(user.id),
        project_id=str(library.project_id) if library.project_id else None,
    )
    return PaperManualBatchTaskRead(task_id=task_id, total=len(entries))


@router.post("/libraries/{library_id}/papers/batch-delete")
async def batch_delete_library_papers(
    library_id: uuid.UUID,
    data: PaperBatchIds,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, int]:
    """批量删除库内论文（非本库的 id 忽略），返回 {deleted}。默认软删；hard=true 彻底删除。"""
    library = await _get_library(session, library_id)
    deleted = await papers_service.delete_library_papers(
        session, library=library, paper_ids=data.paper_ids, hard=data.hard
    )
    return {"deleted": deleted}


@router.post("/libraries/{library_id}/trash/empty")
async def empty_library_trash(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, int]:
    """清空该库回收站：彻底删除库内全部已删除论文成员行。"""
    library = await _get_library(session, library_id)
    deleted = await papers_service.empty_library_trash(session, library=library)
    return {"deleted": deleted}


@router.get("/libraries/{library_id}/tags", response_model=list[TagRead])
async def list_library_tags(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[TagRead]:
    """库标签列表（含引用论文数）。"""
    library = await _get_library(session, library_id)
    rows = await papers_service.list_library_tags(session, library_id=library.id)
    return [TagRead(**row) for row in rows]


@router.get("/libraries/{library_id}/ingest/state", response_model=IngestStateRead)
async def get_library_ingest_state(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> IngestStateRead:
    """该库的建库/同步状态：上次同步时间、抓取进度计数、在跑任务、下次自动同步（可管理者）。"""
    library = await _get_library(session, library_id)
    state = await ingest_service.library_ingest_state(session, library, user=user)
    return IngestStateRead(**state)


@router.post("/libraries/{library_id}/concepts/relink", response_model=ConceptRelinkResult)
async def relink_library_concepts(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ConceptRelinkResult:
    """库作用域概念补建（可管理者）：对本库已编译论文重抽 [[双链]]、建缺失概念并补齐关联。

    幂等；面向历史数据（编译过但概念上链没跑到的论文）。新概念定义分批调 LLM，
    并回填此前留下的占位概念，失败降级为占位、不阻塞。计本库预算。
    """
    library = await _get_library(session, library_id)
    stats, _papers = await concepts_service.link_all_paper_concepts(
        session,
        library_id=library.id,
        llm=get_llm_router(),
        user_id=user.id,
        project_id=library.project_id,
        backfill=True,
    )
    return ConceptRelinkResult(**stats)


@router.get(
    "/libraries/{library_id}/extractions/backfill", response_model=ExtractionBackfillRead
)
async def get_library_extraction_backfill(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> ExtractionBackfillRead:
    """本库方法卡 / 研究缺口还能补多少篇、有没有回填正在跑（空状态据此决定显示什么）。"""
    from app.services.extraction import backfill as backfill_service

    library = await _get_library(session, library_id)
    pending, with_fulltext = await backfill_service.pending_papers(session, library)
    task_id = backfill_service.running_task(library.id)
    return ExtractionBackfillRead(
        task_id=task_id,
        running=task_id is not None,
        pending=len(pending),
        with_fulltext=with_fulltext,
    )


@router.post(
    "/libraries/{library_id}/extractions/backfill",
    response_model=ExtractionBackfillRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def backfill_library_extractions(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
    redis: Redis = Depends(get_redis_dep),
) -> ExtractionBackfillRead:
    """从全文补抽本库的方法卡和研究缺口：后台任务，返回 task_id，进度走 paper-task SSE。

    幂等：已抽过的论文跳过；同一个库已有回填在跑就返回那个任务。没有要抽的论文时
    task_id 为空、不起任务。每篇每个 schema 一次模型调用，所以只在用户点了才跑——
    调研 / 研究任务建库时不自动抽（见 services/extraction/backfill.py）。
    """
    from app.services.extraction import backfill as backfill_service

    library = await _get_library(session, library_id)
    pending, with_fulltext = await backfill_service.pending_papers(session, library)
    launched = await backfill_service.launch_backfill(
        session, library=library, user_id=user.id, redis=redis
    )
    if launched["task_id"] is None and pending:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="TASK_SERVICE_UNAVAILABLE")
    return ExtractionBackfillRead(
        task_id=launched["task_id"],
        running=launched["task_id"] is not None,
        pending=len(pending),
        with_fulltext=with_fulltext,
    )


@router.post("/libraries/{library_id}/index/rebuild")
async def rebuild_library_fulltext_index(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> dict[str, Any]:
    """库作用域全文索引重建（可管理者）：给本库已有全文但缺分段的论文补分段并嵌入。

    幂等：已有分段的论文跳过；新入库论文由建库流水线自动处理，通常无需手动调用。
    """
    library = await _get_library(session, library_id)
    try:
        return await chunks_service.rebuild_library_fulltext_index(
            session,
            library_id=library.id,
            llm=get_llm_router(),
            user_id=user.id,
            project_id=library.project_id,
        )
    except ProgrammingError as e:  # paper_chunks 表还没迁移
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DB_MIGRATION_REQUIRED: 请先执行数据库迁移（make migrate）",
        ) from e


@router.get("/libraries/{library_id}/graph", response_model=GraphResponse)
async def library_graph(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> GraphResponse:
    """库知识图谱：论文 / 作者 / 概念节点与关联边（确定性构建，不走 LLM；按库可见性可读）。"""
    library = await _get_library(session, library_id)
    data = await graph_service.library_graph(session, library_id=library.id)
    return GraphResponse(**data)


@router.get("/libraries/{library_id}/concept-pairs", response_model=list[UnconnectedConceptPair])
async def list_library_concept_pairs(
    library_id: uuid.UUID,
    top: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[UnconnectedConceptPair]:
    """未连接概念对（P2.5 F3，Swanson ABC）：库里「可能有关联但还没人一起研究」的概念组合。

    确定性挖掘（不走 LLM），随读即时计算——数据永远反映当前概念上链结果；
    鉴权与图谱同口径（按库可见性可读）。
    """
    library = await _get_library(session, library_id)
    pairs = await concept_fuels_service.mine_unconnected_pairs(
        session, library_id=library.id, top_n=top
    )
    return [UnconnectedConceptPair(**pair) for pair in pairs]


@router.get("/libraries/{library_id}/notes", response_model=NotebookPage)
async def library_notebook(
    library_id: uuid.UUID,
    q: str | None = Query(default=None),
    paper_id: uuid.UUID | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> NotebookPage:
    """库笔记本：我在该库论文上写的笔记聚合（搜索 + 分页 + 按论文过滤）。"""
    library = await _get_library(session, library_id)
    rows, total = await notes_service.list_library_notes(
        session,
        library_id=library.id,
        author_id=user.id,
        q=q,
        paper_id=paper_id,
        page=page,
        size=size,
    )
    items = [
        NoteWithPaper(
            id=note.id,
            paper_id=note.paper_id,
            author_id=note.author_id,
            author_name=author_name,
            content=note.content,
            created_at=note.created_at,
            updated_at=note.updated_at,
            paper_title=paper_title,
        )
        for note, author_name, paper_title in rows
    ]
    return NotebookPage(items=items, total=total, page=page, size=size)


@router.post("/libraries/{library_id}/chat")
async def chat_with_library(
    library_id: uuid.UUID,
    data: PaperChatRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> StreamingResponse:
    """库文献对话：跨库内文献检索 + stage=reading 流式回答（按库可见性可读，费用记个人）。

    事件：``sources``（引用来源清单）→ ``delta``* → ``done``；错误 ``error`` 后关流。
    """
    library = await _get_library(session, library_id)
    user_id = user.id  # 先快照：检索失败路径的 rollback 会使 ORM 对象过期
    project_id = library.project_id
    history = library_chat_service.history_from_turns(data.history[-20:])  # 最多 10 轮
    llm = get_llm_router()
    messages, sources = await library_chat_service.build_library_messages_for_library(
        session, library=library, question=data.question, history=history, llm=llm, user_id=user_id
    )

    return chat_stream_response(
        messages, sources, user_id=user_id, project_id=project_id, log_label="library chat"
    )


@router.post("/libraries/{library_id}/qa", response_model=LibraryQaResponse)
async def library_qa(
    library_id: uuid.UUID,
    data: LibraryQaRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> LibraryQaResponse:
    """库级深度问答（agentic RAG，#644）：证据先行的一问一答，非流式。

    与 ``/chat``（单趟检索 + 流式闲聊）互补：这里跑完整的四件套流水线（查询扩展 →
    引文图补召回 → 重排 → 证据先行作答），返回结构化证据集，每条引用都可回溯到
    库内片段。按库可见性可读，费用记个人。
    """
    library = await _get_library(session, library_id)
    try:
        result = await library_rag_service.answer(
            session,
            library.id,
            data.question,
            user_id=user.id,
            max_rounds=data.max_rounds,
        )
    except ProgrammingError as e:  # paper_chunks 表还没迁移
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DB_MIGRATION_REQUIRED: 请先执行数据库迁移（make migrate）",
        ) from e
    except Exception as e:
        # 模型或向量服务一时不可用（503、限流、连接断开）：说「稍后再试」，不是 500 堆栈
        typed = classify_llm_error(e)
        if typed is not None and typed.transient:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM_UNAVAILABLE"
            ) from e
        raise
    return LibraryQaResponse(**result)


# ---- P6 治理：重复论文合并 ----


@router.get(
    "/libraries/{library_id}/duplicate-candidates",
    response_model=list[DuplicateCandidateGroup],
)
async def list_duplicate_candidates(
    library_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> list[DuplicateCandidateGroup]:
    """库内疑似重复论文（可管理者）：arxiv/doi 同源不同行，或规范化标题相同。"""
    library = await _get_library(session, library_id)
    groups = await paper_merge_service.duplicate_candidates(session, library_id=library.id)
    return [DuplicateCandidateGroup(**group) for group in groups]


@router.post("/papers/merge", response_model=PaperMergeResult)
async def merge_papers(
    data: PaperMergeRequest,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(current_active_user),
) -> PaperMergeResult:
    """合并重复论文（不可撤销）：drop 行的全部归属并入 keep 后删除 drop。

    只合并库里的论文：keep/drop 都不在任何方向库里时拒绝（403）。
    """
    in_a_library = (
        await session.execute(
            select(LibraryPaper.id)
            .where(LibraryPaper.paper_id.in_([data.keep_id, data.drop_id]))
            .limit(1)
        )
    ).first()
    if in_a_library is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="PAPER_MERGE_FORBIDDEN")
    try:
        report = await paper_merge_service.merge_papers(
            session, keep_id=data.keep_id, drop_id=data.drop_id
        )
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return PaperMergeResult(
        kept_id=data.keep_id,
        dropped_id=data.drop_id,
        dropped_dedup_key=report.pop("dropped_dedup_key"),
        details={k: v for k, v in report.items() if k not in ("kept_id", "dropped_id")},
    )
