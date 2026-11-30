"""wiki ingest 动作（Voyage kinds ``wiki_bootstrap`` / ``wiki_ingest`` 的固定计划执行体）。

流水线（docs/task-system.md §7（原 api-m2.md §7））：
    wiki.search_candidates → wiki.snowball → wiki.score_relevance →
    wiki.fetch_compile → wiki.link_concepts → wiki.daily_digest →
    wiki.trend_synthesize → wiki.update_watermark

``wiki.fetch_compile`` 让每篇论文各自走「取全文 → 写解读 → 建索引」；以前的
``wiki.fetch_extract`` + ``wiki.compile`` 两步仍注册着（存量计划续跑、补写解读用）。

健壮性约定：
- 每篇论文独立 try/except，单篇失败不打断批处理；observation 汇总
  {processed, succeeded, failed: [{id, error}]}；
- 断点恢复按 Paper.status 幂等：已打分/已编译的论文不会重复调 LLM；
- 判断性任务（打分/编译/概念定义）走 core/llm 路由，其余全为确定性代码。
"""

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.voyage.actions import ActionContext, register
from app.agents.voyage.actions_ideas import cosine_similarity
from app.core.db import get_sessionmaker
from app.core.embedding_space import active_space
from app.core.texts import coded, render, say
from app.models.activity import Activity
from app.models.base import utcnow
from app.models.daily_feed import DailyFeedEntry
from app.models.library_direction import DirectionLibrary, LibraryPaper
from app.models.paper import Paper, PaperChunk, new_paper
from app.models.research_digest import LibraryResearchDigest
from app.models.voyage import VoyageRun, VoyageStep
from app.schemas.ingest import TIME_RANGE_DAYS
from app.services import file_projection, literature_settings
from app.services.affiliations import (
    apply_author_affiliations,
    extract_author_affiliations_llm,
    get_affiliation_extraction_mode,
)
from app.services.chunks import (
    embed_pending_chunks,
    embed_pending_chunks_for_papers,
    ensure_paper_chunks,
    sync_abstract_chunk_vectors,
)
from app.services.concepts import link_all_paper_concepts
from app.services.dedup import pool_dedup_key
from app.services.embedding import (
    chunks_with_vector,
    embed_documents,
    embed_query,
    paper_vectors,
    papers_with_vector,
    upsert_paper_vector,
)
from app.services.figure_annotate import annotate_figures, figures_annotated
from app.services.libraries import (
    ensure_membership,
    find_pool_paper,
    get_library_for_project,
    library_definition,
    rejected_paper_ids,
    remember_rejected,
)
from app.services.literature import (
    get_arxiv_client,
    get_openalex_client,
    get_s2_client,
    survey_search,
)
from app.services.literature import sources as literature_sources
from app.services.literature.arxiv import normalize_arxiv_id
from app.services.literature.pdf_extract import extract_figures, extract_full_text, save_pdf
from app.services.paper_enrich import paper_embedding_text
from app.services.paper_identifiers import semantic_scholar_ref
from app.services.paper_wiki import upsert_wiki
from app.services.papers import PAPER_STATUS_GROUPS, delete_membership_hard
from app.services.relevance import (
    build_direction_query,
    build_relevance_context,
    score_paper_relevance,
)
from app.services.research_digest import create_daily_digest, synthesize_rolling_trends
from app.services.wiki_compile import compile_paper

logger = logging.getLogger(__name__)

DEFAULT_KNOBS: dict[str, Any] = {
    "months_back": 6,
    "max_papers": 150,
    "relevance_threshold": 0.8,
    "snowball_depth": 1,
    "compile_top_n": 50,
    "unlimited": False,
}

# 检索/打分的安全上限。这是防失控的天花板，不是常规取数口径——常规口径是用户填的
# 「最大检索篇数」（max_papers，上限 500）。
_MAX_CANDIDATES_CAP = 500

# 最大化模式（knobs.unlimited=True）的安全哨兵：检索/打分/抽取/编译均按「窗口内全量」
# 处理，不再受 max_papers/compile_top_n/_MAX_CANDIDATES_CAP 截断；此哨兵只防真正失控
# （查询发散/外部 API 异常返回海量条目），正常调研窗口远达不到。
_UNLIMITED_SENTINEL = 10_000

# 最大化模式下单次运行补齐 chunk embedding 的哨兵上限（全量论文 × 每篇 ≤120 段）；
# 默认模式沿用 services/chunks.py 的 2000/次（剩余随每日同步补齐）。
_UNLIMITED_CHUNK_SENTINEL = 1_000_000


def _unlimited(knobs: dict[str, Any]) -> bool:
    return bool(knobs.get("unlimited"))


# observation 里给用户看的论文/概念清单上限（避免 observation JSON 过大）
_OBS_LIST_CAP = 30

# 打分/编译的逐篇 LLM 调用有界并发上限：底层走 LiteLLM（有速率限制，并发高了回 503）。
# 以前是 5：60 篇打分 130 秒；20 篇解读（每篇一次一两分钟的长流式调用）要 4 波、8.4 分钟。
# 8 路下解读是 3 波；撞上限流的调用由各自的重试接住（打分批尾补试、流式整段重试）。
# 每个并发任务用自己独立的 AsyncSession（见 _gather_bounded 调用点），逐篇 commit，
# 断点续跑语义（按 Paper.status 幂等）保持不变。
_LLM_CONCURRENCY = 8
# 下载 PDF + 抽全文的并发上限（arXiv 对同一来源的并发下载不友好，取保守值）与单篇时限。
# 实测 20 篇串行 11.4 分钟，其中一篇慢 PDF 独占 3 分钟；超时的那篇退化为只用摘要，
# 不拖住其余论文，事后可以在论文页重新取全文。
_FETCH_CONCURRENCY = 5
_PDF_TIME_BUDGET_S = 120.0


async def _gather_bounded(limit: int, coros: list[Any]) -> list[Any]:
    """信号量限流地并发跑一批协程，返回结果列表（异常以对象形式就地保留）。

    - 单篇失败被 ``return_exceptions=True`` 捕获为结果项，不打断其他并发任务；
    - CancelledError（worker 被杀）也会被捕获为结果项——调用方需在汇总前检测并原样
      上抛，才能触发引擎的断点续跑（否则会被误当作单篇失败吞掉）。
    """
    sem = asyncio.Semaphore(limit)

    async def run(coro: Any) -> Any:
        async with sem:
            return await coro

    return await asyncio.gather(*(run(c) for c in coros), return_exceptions=True)


def _reraise_if_cancelled(results: list[Any]) -> None:
    """并发结果里若含 CancelledError（worker 被杀），原样上抛以触发断点续跑。"""
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result


def _paper_brief(papers: list[Paper]) -> list[dict[str, str]]:
    return [{"id": str(p.id), "title": p.title} for p in papers[:_OBS_LIST_CAP]]


# ---- 公共小件 ----


def resolve_knobs(raw: Any) -> dict[str, Any]:
    knobs = dict(DEFAULT_KNOBS)
    if isinstance(raw, dict):
        for key in DEFAULT_KNOBS:
            if raw.get(key) is not None:
                knobs[key] = raw[key]
    return knobs


def _params(ctx: ActionContext) -> dict[str, Any]:
    params = (ctx.checkpoint or {}).get("params")
    return params if isinstance(params, dict) else {}


def _knobs(ctx: ActionContext) -> dict[str, Any]:
    return resolve_knobs(_params(ctx).get("knobs"))


def _mode(ctx: ActionContext) -> str:
    """本次运行的收集模式：``search`` | ``snowball`` | ``incremental``。

    ``bootstrap`` 是 ``search`` 的旧名；存量任务的 checkpoint 里还写着它。
    """
    mode = _params(ctx).get("mode")
    if mode == "bootstrap":
        return "search"
    if mode in ("search", "snowball", "incremental"):
        return mode
    return "incremental" if ctx.run.kind == "wiki_ingest" else "search"


async def _resolve_library(session: AsyncSession, ctx: ActionContext) -> DirectionLibrary | None:
    """P9a：库化任务优先按 ``run.library_id`` 直接定位方向库；回退起源课题解析（兼容
    库化前建的存量 run）。独立库（无起源课题）也能由此拿到自己的库。"""
    if ctx.run.library_id is not None:
        library = await session.get(DirectionLibrary, ctx.run.library_id)
        if library is not None:
            return library
    if ctx.run.project_id is not None:
        return await get_library_for_project(session, ctx.run.project_id)
    return None


def _ingest_billing_owner(library: DirectionLibrary) -> uuid.UUID | None:
    """ingest LLM 调用记在谁的用量上：建库的人（submitted_by）。token 记账另按
    library_id 落库（经调用参数带上）。"""
    return library.submitted_by


def _parse_iso(value: Any) -> datetime | None:
    """来源给的发表日期 → datetime；认不出来返回 None，**任何输入都不抛错**。

    各来源给的形状不一样：ISO 字符串、只有年月的字符串、Crossref 的
    ``{"date-parts": [[2024, 5]]}``、null、数字。以前只接字符串，Crossref 的每条记录
    都在这里抛 TypeError，这个来源每次都整个失败。
    """
    if not value or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        from app.services.literature.multi_source import date_parts_iso

        value = date_parts_iso(value) if isinstance(value, dict | list | tuple) else None
        if not value:
            return None
    text = value.strip().replace("Z", "+00:00")
    for candidate in (text, f"{text}-01", f"{text}-01-01"):  # 2024-05、2024 也认
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


async def _existing_keys(
    session: AsyncSession, library_id: uuid.UUID
) -> tuple[set[str], set[str], set[str]]:
    """库内去重键：arxiv_id / doi / 标题小写（本库已有成员的论文不再重复入库）。"""
    rows = (
        await session.execute(
            select(Paper.arxiv_id, Paper.doi, Paper.title)
            .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
            .where(LibraryPaper.library_id == library_id)
        )
    ).all()
    arxiv_ids = {a for a, _, _ in rows if a}
    dois = {d.lower() for _, d, _ in rows if d}
    titles = {t.strip().lower() for _, _, t in rows if t}
    return arxiv_ids, dois, titles


# Postgres 在并发写下检测到环就挑一个事务牺牲掉，这是正常行为而不是错误：
# 40P01 死锁 / 40001 序列化失败，两者都该重试而不是让整个步骤挂掉。
_RETRYABLE_SQLSTATES = frozenset({"40P01", "40001"})
_DEADLOCK_RETRIES = 3


def _is_retryable_conflict(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code in _RETRYABLE_SQLSTATES


def _scored_in_this_run(ctx: ActionContext):
    """限定「本次运行打分收下的论文」的查询条件。

    以前取全文/编译都是扫全库所有 status='scored' / 'fetched' 的行，于是
    「本次通过筛选 1 篇」后面跟着「下载 12 个 PDF」——两个数字统计的不是同一批
    论文，看着像对不上。

    按打分时写进成员行的 ``scored_run_id`` 筛，而不是靠 checkpoint 记 id：步骤中途
    崩溃、恢复后重跑时，checkpoint 里那份记录会丢，崩溃前已打分的论文就再也进不了
    后续步骤；而 scored_run_id 落在库里，恢复后照样认得出来。

    也不用 ``scored_at >= run.created_at`` 划时间窗口：那两个时间戳分别取自建任务时刻
    和打分时刻的系统墙钟，只要中间发生 NTP 回拨（或 API 与 worker 不在一台机器上、
    时钟有偏差），刚打完分的论文就会落在窗口外，被静默排除在取全文/编译之外——
    生产上「已打分却没全文」的积压正是这么来的。运行 id 是恒等比较，与时钟无关。
    """
    return LibraryPaper.scored_run_id == ctx.run.id


def _compile_only_ids(ctx: ActionContext) -> list[uuid.UUID] | None:
    """补写解读任务点名要写的论文 id；普通收集任务返回 None。

    ``_scored_in_this_run`` 只认本次打分的那批，上一次没写成的解读永远轮不到；补写
    任务（params.compile_only）没有打分这一步，改按建任务时记下的论文 id 认。
    """
    params = _params(ctx)
    if params.get("compile_only") is not True:
        return None
    ids: list[uuid.UUID] = []
    for item in params.get("paper_ids") or []:
        try:
            ids.append(uuid.UUID(str(item)))
        except (TypeError, ValueError):
            continue
    return ids


async def _insert_pooled_with_retry(
    session: AsyncSession, **kwargs: Any
) -> tuple[Paper | None, str | None]:
    """插入一篇池论文并**立刻提交**；撞上并发冲突就回滚重试。返回 (论文, 放弃原因)。

    为什么逐篇提交：整步一个事务时，每插一行都会在 ``papers.dedup_key`` 唯一索引上
    持锁到步骤结束（实测能到几分钟）。而各库是并行同步的、方向又都在 AI 领域，
    Semantic Scholar 返回的引文大量重叠、插入顺序还各不相同——两个事务互等对方
    未提交的行，正好成环。逐篇提交把锁窗口从几分钟压到毫秒级。

    真撞上了也只丢这一篇：重试三次仍冲突就记进 failed 继续跑，不再让整步作废、
    把已经拿到的上百篇引文一起丢掉。
    """
    for attempt in range(_DEADLOCK_RETRIES):
        try:
            paper = await _pool_paper_or_new(session, **kwargs)
            await session.commit()
            return paper, None
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 只吞冲突类，其余照抛
            await session.rollback()
            if not _is_retryable_conflict(e):
                raise
            if attempt == _DEADLOCK_RETRIES - 1:
                return None, f"{type(e).__name__}: {e}"
            logger.warning("snowball insert conflict, retry %d", attempt + 1)
            await asyncio.sleep(0.2 * (attempt + 1))
    return None, None


async def _pool_paper_or_new(
    session: AsyncSession,
    *,
    library_id: uuid.UUID,
    make_paper: Any,
    arxiv_id: str | None,
    doi: str | None,
    title: str,
    year: int | None,
    authors: list[Any] | None,
    skip_ids: set[str] | frozenset[str] = frozenset(),
) -> Paper | None:
    """写路径统一入口：先按 dedup 键查全局内容池，命中只建成员行（pool hit，
    跳过重复解析），未命中用 ``make_paper()`` 建新内容池行 + 成员行。

    返回本次新加入库的 Paper；本库已有成员行、或池论文在 ``skip_ids`` 里（本库判过
    不收的）时返回 None（跳过）。
    """
    key = pool_dedup_key(arxiv_id=arxiv_id, doi=doi, title=title, year=year, authors=authors)
    pooled = await find_pool_paper(session, arxiv_id=arxiv_id, doi=doi, dedup_key=key)
    if pooled is not None and str(pooled.id) in skip_ids:
        return None
    if pooled is not None:
        _, created = await ensure_membership(
            session, library_id=library_id, paper_id=pooled.id, status="candidate"
        )
        if not created:
            return None
        logger.info("paper pool hit: %s (%s)", pooled.id, title[:60])
        return pooled
    paper = make_paper()
    paper.dedup_key = key
    session.add(paper)
    await session.flush()
    await ensure_membership(session, library_id=library_id, paper_id=paper.id, status="candidate")
    return paper


# ---- 1. 检索候选（arXiv） ----


async def _rank_feed_by_similarity(
    ctx: ActionContext,
    session: AsyncSession,
    *,
    direction: str,
    papers: list[Paper],
    limit: int,
) -> tuple[list[Paper], bool]:
    """按与研究方向的向量相似度给每日池论文粗排，取前 ``limit``。

    ``direction`` 由 :func:`build_direction_query` 组好（方向描述 + 收录关键词）——
    只用 statement 的话，方向描述写得含糊的库会被排得很差，而关键词恰恰是这类库表达
    意图的主要方式。

    返回 (排序后的论文, 是否真的排过序)。**这是排序不是过滤**——嵌入不可用时原样返回，
    宁可多送几篇去打分，也不能因为向量缺失让这个库一篇都收不到。

    只跟激活空间下的论文向量比：方向向量与论文向量必须出自同一个模型，否则这个粗排
    就是在按噪声挑论文，而且不会有任何报错。

    直接在 Python 里算余弦：每日池只有几百行，不需要走 services/vector_search.py。
    """
    if not direction.strip():
        return papers[:limit], False
    try:
        vector, space = await embed_query(
            session,
            direction[:2000],
            user_id=ctx.run.created_by,
            project_id=ctx.run.project_id,
            library_id=ctx.run.library_id,
            voyage_id=ctx.run.id,
        )
    except Exception:  # noqa: BLE001 — provider 不支持嵌入 / 尚无向量空间：退回不排序
        logger.warning("feed ranking embed failed for library %s", ctx.run.library_id)
        return papers[:limit], False
    vectors = await paper_vectors(session, [p.id for p in papers], space)
    if not vectors:
        return papers[:limit], False
    scored = [(cosine_similarity(vector, vectors[p.id]), p) for p in papers if p.id in vectors]
    scored.sort(key=lambda x: -x[0])
    ranked = [p for _, p in scored]
    # 没建向量的排在后面而不是丢掉（同上：粗排不该有排除语义）
    ranked.extend(p for p in papers if p.id not in vectors)
    return ranked[:limit], True


async def _collect_from_daily_feed(
    ctx: ActionContext,
    session: AsyncSession,
    *,
    library: DirectionLibrary,
    direction: str,
    exclude: list[str],
    limit: int,
    sources: list[str],
) -> dict[str, Any]:
    """增量同步的候选来源之一：每日论文池，不碰源站。

    **只取本库选了的源带来的条目**（``sources``，#821）。以前整池一起排：池子主要是
    arXiv 公告，一个只选了 PubMed 的库会被送去对着它们做相似度排序，拿到的全是它
    明说不要的来源。没记来源的旧条目（``sources`` 为空）照旧对所有库开放。

    取**整张 daily_feed_entries**、不加时间窗——``cleanup_expired`` 已经保证这张表里
    只有保留期内的行，表本身就是那个窗口。全量重扫是有意的：上次同步失败/欠费/被暂停
    之后，下一次会自动把落下的补上，不会「漏一天就永久丢失」。

    重复送打分由 :func:`_existing_keys` 挡掉——它不按 status 过滤，所以昨天已判
    ``excluded`` 的论文今天不会再花一次 LLM。

    **不按分类、也不按「包括关键词」筛**：它们只在检索模式下用来构造 arXiv 查询。两者
    都是硬门槛，配窄了会让库悄无声息颗粒无收，而「0 篇」和「今天确实没有相关论文」在
    界面上无法区分。

    **「排除关键词」是例外，这里会硬过滤。** 那是用户明确说「我不要这个」，漏掉它是
    失职而不是保守；过滤掉多少篇会记进观测，不至于无声无息。
    """
    # 扫描范围（管理员可配，默认 since_last）：
    # - since_last：从本库上次成功同步那天算起。正常就是当天那批（省），漏了几天会
    #   自动多扫几天（能自愈）——这两件事本来要在 daily 和 full 之间二选一。
    # - daily：只扫当天。最省，但漏掉的永久错过（arXiv 不会再给第二次）。
    # - full：扫整张表。最稳，代价是重复排序几千篇早就处理过的。
    from app.services.daily_feed import get_sync_scope

    scope = await get_sync_scope(session)
    stmt = (
        select(Paper, DailyFeedEntry.feed_date, DailyFeedEntry.sources)
        .join(DailyFeedEntry, DailyFeedEntry.paper_id == Paper.id)
        .order_by(DailyFeedEntry.feed_date.desc())
    )
    since_day: Any = None
    if scope == "daily":
        since_day = datetime.now(UTC).date()
        stmt = stmt.where(DailyFeedEntry.feed_date == since_day)
    elif scope == "since_last":
        last = _parse_iso(((library.ingest_state or {}).get("last_run") or {}).get("finished_at"))
        # 没有上次记录（首次同步）就按全量走：宁可多扫一轮，也不能开局就漏
        if last is not None:
            since_day = last.astimezone(UTC).date()
            stmt = stmt.where(DailyFeedEntry.feed_date >= since_day)
    all_rows = (await session.execute(stmt)).all()
    wanted = set(sources)
    rows = [(p, d) for p, d, srcs in all_rows if not srcs or wanted & set(srcs)]
    skipped_other_sources = len(all_rows) - len(rows)
    feed_latest = max((d for _, d in rows), default=None)
    # 判过且没通过的直接跳过：它们的成员行已被删掉，去重集合挡不住，而扫描窗口
    # 和上次同步那天是重叠的——不挡的话今天淘汰的几百篇明天会再打一次分。
    rejected = rejected_paper_ids(library)
    feed_papers = [p for p, _ in rows if str(p.id) not in rejected]
    skipped_rejected = len(rows) - len(feed_papers)

    excluded_by_terms = 0
    if exclude:
        norm = [e.lower() for e in exclude if e.strip()]
        kept: list[Paper] = []
        for paper in feed_papers:
            hay = f"{paper.title or ''} {paper.abstract or ''}".lower()
            if any(term in hay for term in norm):
                excluded_by_terms += 1
                continue
            kept.append(paper)
        feed_papers = kept

    ranked, did_rank = await _rank_feed_by_similarity(
        ctx, session, direction=direction, papers=feed_papers, limit=limit
    )

    arxiv_ids, dois, titles = await _existing_keys(session, library.id)
    selected: list[Paper] = []
    already = 0
    for paper in ranked:
        aid = paper.arxiv_id
        title = (paper.title or "").strip()
        doi = (paper.doi or "").lower() or None
        if not title:
            continue
        if (aid and aid in arxiv_ids) or (doi and doi in dois) or title.lower() in titles:
            already += 1
            continue
        # 论文已经在内容池里（每日推送建的就是池论文），只需要补一条成员行。
        # 以 created 为准而不是只信上面的去重集合：那三个集合按 arxiv_id/doi/标题建，
        # 标题为空的存量论文一个都进不去，只靠集合会把「早就在库里」误报成新增。
        _, created = await ensure_membership(
            session, library_id=library.id, paper_id=paper.id, status="candidate"
        )
        if not created:
            already += 1
            continue
        if aid:
            arxiv_ids.add(aid)
        if doi:
            dois.add(doi)
        titles.add(title.lower())
        selected.append(paper)

    return {
        "feed_total": len(rows),
        "feed_other_sources": skipped_other_sources,
        "feed_scope": scope,
        "skipped_previously_rejected": skipped_rejected,
        "feed_since": since_day.isoformat() if since_day else None,
        "excluded_by_terms": excluded_by_terms,
        "feed_ranked": did_rank,
        "after_vector_rank": len(ranked),
        "already_in_library": already,
        "selected": selected,
        "feed_latest_date": feed_latest.isoformat() if feed_latest else None,
    }


def _entry_from_candidate(item: Any) -> dict[str, Any]:
    """通用源的 LiteratureCandidate → 入库用的 entry。

    arXiv 那条路直接拿源原生记录（带 arxiv_id / published），通用源经 search 出来的
    已经归一化成 candidate，字段名对不上——不映射的话标题能进、去重键全丢，
    同一篇论文会在下次检索时再插一遍。
    """
    meta = item.metadata if isinstance(getattr(item, "metadata", None), dict) else {}
    return {
        # 非 arXiv 源多半没有 arxiv_id；metadata 里带了就用上，去重才认得出同一篇
        "arxiv_id": meta.get("arxiv_id") or meta.get("arxiv"),
        "title": item.title,
        "doi": item.doi,
        "authors": item.authors,
        "abstract": item.abstract,
        "year": item.year,
        "primary_category": item.venue,
        "url": item.url,
        "published": meta.get("published"),
    }


class _LibraryInserter:
    """把源条目按三方键（arxiv_id / doi / 标题）+ 全局内容池去重后加进一个库。

    检索模式与增量同步共用。边插边更新去重键集合，同一次运行里不同源给出的同一篇
    不会重插；池中已有的论文只建成员行（跳过重复解析）。``rejected`` 里的池论文
    （本库判过不收的）直接跳过——增量同步每天都跑，不挡的话同一批会被天天重新打分。
    """

    def __init__(
        self,
        session: AsyncSession,
        library_id: uuid.UUID,
        *,
        arxiv_ids: set[str],
        dois: set[str],
        titles: set[str],
        rejected: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        self.session = session
        self.library_id = library_id
        self.arxiv_ids = arxiv_ids
        self.dois = dois
        self.titles = titles
        self.rejected = rejected
        self.new_papers: list[Paper] = []

    async def insert(self, entry: dict[str, Any], source: str) -> bool:
        aid = entry.get("arxiv_id")
        title = (entry.get("title") or "").strip()
        doi = (entry.get("doi") or "").lower() or None
        if not title:
            return False
        if (
            (aid and aid in self.arxiv_ids)
            or (doi and doi in self.dois)
            or (title.lower() in self.titles)
        ):
            return False

        def make_paper() -> Paper:
            # 外部标识只记有值的：以前写成 {"arxiv": aid}，非 arXiv 源的论文存下
            # 一个 {"arxiv": None}，PMID 则根本没地方放
            external_ids = {
                key: value
                for key, value in (
                    ("arxiv", aid),
                    ("doi", entry.get("doi")),
                    ("pmid", entry.get("pmid")),
                )
                if value
            }
            return new_paper(
                source=source,
                arxiv_id=aid,
                doi=entry.get("doi"),
                external_ids=external_ids or None,
                title=title,
                authors=entry.get("authors"),
                abstract=entry.get("abstract"),
                year=entry.get("year"),
                venue=entry.get("primary_category"),
                url=entry.get("url"),
                published_at=_parse_iso(entry.get("published")),
            )

        paper = await _pool_paper_or_new(
            self.session,
            library_id=self.library_id,
            make_paper=make_paper,
            arxiv_id=aid,
            doi=doi,
            title=title,
            year=entry.get("year"),
            authors=entry.get("authors"),
            skip_ids=self.rejected,
        )
        if aid:
            self.arxiv_ids.add(aid)
        if doi:
            self.dois.add(doi)
        self.titles.add(title.lower())
        if paper is None:
            return False
        self.new_papers.append(paper)
        return True


#: 通用来源一次检索最多花多久（每个来源各算）。到点就用已经拿到的，记成它的一条错误
_SOURCE_TIME_BUDGET_S = 90.0


async def _settle_after_failure(inserter: _LibraryInserter) -> None:
    """一个来源中途失败：把它已经插进来的那几篇提交掉；提交不了就回滚，并把没落库的
    从「新加入」清单里拿掉（回滚后再碰那些对象会出错）。"""
    from sqlalchemy import inspect as sa_inspect

    session = inserter.session
    try:
        await session.commit()
        return
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        await session.rollback()
    kept: list[Paper] = []
    for paper in inserter.new_papers:
        if sa_inspect(paper).persistent:
            await session.refresh(paper)
            kept.append(paper)
    inserter.new_papers[:] = kept
    await session.commit()


async def _search_generic_sources(
    inserter: _LibraryInserter,
    *,
    source_ids: list[str],
    terms: list[str],
    since: datetime,
    until: datetime,
    limit: int,
    errors: list[str],
    failures: list[dict[str, str]] | None = None,
    counts: dict[str, int] | None = None,
    runtime_settings: dict[str, Any] | None = None,
) -> int:
    """arXiv 以外的源走注册表的通用 search；返回抓到的条数。

    **每个关键词短语各查一次**，结果合并（靠去重挡掉重复的），和 arXiv 那条路的
    「任一关键词命中」同一个意思。以前是把全部短语用空格拼成一个查询：这些源把
    查询里的词当作都要出现，六个短语拼起来就成了一句几乎没有论文能同时满足的长
    查询——实测 OpenAlex 对拼接后的查询只回 10 篇，而且多数不相干。

    它们没有分页续跑——限流问题集中在 arXiv，别的源没这个包袱。时间窗只能按年
    （``SourceSearchRequest`` 只有年份），窗口内按相关性取。单个源失败记进
    ``errors``（给人看的一句话）和 ``failures``（结构化的 ``{source, error}``，研究据此
    判断「是不是每个来源都连不上」），不拖垮其余源；失败之前已经拿到的照样算数。
    ``counts`` 记每个源各拿到几条。

    **篇数怎么分**：先每个源一份（``limit`` 均分）。有的源失败了、或者没拿满它那一份，
    空出来的名额再由拿满了的源补（第二遍，多要一截）——以前不补：三个源坏了两个，
    填 30 只进来 10 篇。

    **每次出网之前先提交**。以前插完一批只 flush，写事务一直开到整个函数结束：
    SQLite 同一时刻只有一个写者，这个事务开着去等下一个来源的 HTTP（被限流时一等
    几十秒），同时在跑的别的任务全都卡在写锁上，等过超时就是 database is locked。
    提前提交的论文不会重复：去重按库里已有的条目。
    """
    if not source_ids or not terms:
        return 0
    from app.schemas.literature_discovery import SourceSearchRequest

    session = inserter.session
    per_source = max(1, limit // len(source_ids))
    got: dict[str, int] = {}
    adapters: dict[str, Any] = {}

    async def search_source(source_id: str, quota: int, *, offset: int) -> None:
        """向一个源再要 ``quota`` 篇（已经拿过 ``offset`` 篇：多要这么多，靠去重跳过）。"""
        adapter = adapters[source_id]
        per_term = max(1, -(-(quota + offset) // len(terms)))  # 向上取整
        want = quota + offset
        seen = 0
        for term in terms:
            if seen >= want:
                break
            await session.commit()  # 出网之前不留着写事务
            page = await adapter.search(
                SourceSearchRequest(
                    query=term,
                    start_year=since.year,
                    end_year=until.year,
                    limit=min(per_term, want - seen),
                )
            )
            for item in page.items:
                await inserter.insert(_entry_from_candidate(item), source_id)
            await session.commit()
            seen += len(page.items)
            got[source_id] = max(got.get(source_id, 0), seen)  # 中途失败时已拿到的也算

    async def guarded(source_id: str, quota: int, *, offset: int = 0) -> None:
        try:
            await asyncio.wait_for(
                search_source(source_id, quota, offset=offset), timeout=_SOURCE_TIME_BUDGET_S
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 单个源失败不拖垮其余
            await _settle_after_failure(inserter)
            logger.warning("library search failed for %s", source_id, exc_info=True)
            errors.append(f"{source_id}：{type(e).__name__}")
            if failures is not None:
                failures.append({"source": source_id, "error": f"{type(e).__name__}: {e}"[:300]})
            failed.add(source_id)

    failed: set[str] = set()
    for source_id in source_ids:
        adapter = literature_sources.search_adapter(source_id, runtime_settings)
        if adapter is None:
            errors.append(f"{source_id}：当前不可用")
            if failures is not None:
                failures.append({"source": source_id, "error": "unavailable"})
            failed.add(source_id)
            continue
        adapters[source_id] = adapter
        await guarded(source_id, per_source)

    # 第二遍：空出来的名额交给拿满了自己那一份的源（没拿满的说明它已经没有更多了）
    shortfall = limit - sum(got.values())
    full = [s for s in source_ids if s not in failed and got.get(s, 0) >= per_source]
    if shortfall > 0 and full and (failed or len(full) < len(source_ids)):
        extra = max(1, -(-shortfall // len(full)))
        for source_id in full:
            await guarded(source_id, extra, offset=got[source_id])

    if counts is not None:
        for source_id, n in got.items():
            if n:
                counts[source_id] = counts.get(source_id, 0) + n
    return sum(got.values())


#: 库的 definition 里没有来源时用哪些。**只有存量库会走到这里**：新库在建库时就按
#: 学科写入了来源（services/libraries.create_library，#821）。保持 arXiv＝这些库
#: 在有「来源」这个字段之前的真实行为，逐字节不变。
DEFAULT_LIBRARY_SOURCES = ("arxiv",)


def _configured_sources(keywords_def: dict[str, Any]) -> list[str]:
    """本库声明的检索来源，按注册表过滤掉当前拿不到的。

    过滤而不是报错：源可能只是暂时没配密钥。剩下的照抓，少掉的在诊断里说明——
    「这个源没装」和「这个源今天没有结果」必须可区分（同每日池的口径）。
    """
    raw = keywords_def.get("sources")
    wanted = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    if not wanted:
        wanted = list(DEFAULT_LIBRARY_SOURCES)
    available = {sid for sid, _ in literature_sources.sources_with_capability("search")}
    return [s for s in wanted if s in available]


def _latest_source_date(entries: list[dict[str, Any]]) -> str | None:
    dates = [parsed for entry in entries if (parsed := _parse_iso(entry.get("published")))]
    return max(dates).isoformat() if dates else None


class SourcesUnreachableError(RuntimeError):
    """调研检索一篇都没拿到，而且每个来源都报了错：连不上，过一会儿再试可能就好。"""

    transient = True
    code = "NETWORK"
    user_message = "文献来源都连不上"


async def _insert_committed(inserter: _LibraryInserter, entry: dict[str, Any], source: str) -> bool:
    """插一篇并立刻提交；撞上「别的任务刚好插了同一篇」就回滚再来一次（这次会命中池）。

    逐篇提交：写锁每次只占几毫秒，几条研究同时建库也不会互相卡住。
    """
    for _attempt in range(2):
        try:
            inserted = await inserter.insert(entry, source)
            await inserter.session.commit()
            return inserted
        except IntegrityError:
            # 回滚会让会话里的对象过期；之前插进来的都已各自提交，重新读回来即可
            await inserter.session.rollback()
            for paper in inserter.new_papers:
                await inserter.session.refresh(paper)
            await inserter.session.commit()
    return False


def _entry_source(entry: dict[str, Any], sources: set[str]) -> str:
    """这篇记成从哪个来源来的：有 arXiv 编号就记 arXiv（能下到全文），否则按字母序取一个。"""
    if entry.get("arxiv_id") or "arxiv" in sources:
        return "arxiv"
    return sorted(sources)[0] if sources else "search"


async def _insert_entries(
    library_id: uuid.UUID, items: list[tuple[dict[str, Any], str]]
) -> tuple[list[Paper], str | None]:
    """把一批条目插进库（逐篇提交），返回 (新加入的论文, 这批里最新的发表日期)。"""
    async with get_sessionmaker()() as session:
        library = await session.get(DirectionLibrary, library_id)
        arxiv_ids, dois, titles = await _existing_keys(session, library_id)
        inserter = _LibraryInserter(
            session,
            library_id,
            arxiv_ids=arxiv_ids,
            dois=dois,
            titles=titles,
            rejected=rejected_paper_ids(library) if library is not None else frozenset(),
        )
        await session.commit()  # 上面只读；不留着事务
        for entry, source in items:
            if entry.get("arxiv_id"):
                entry = entry | {"arxiv_id": normalize_arxiv_id(str(entry["arxiv_id"]))}
            await _insert_committed(inserter, entry, source)
        return list(inserter.new_papers), _latest_source_date([e for e, _ in items])


async def _survey_search(
    ctx: ActionContext,
    *,
    now: datetime,
    library_id: uuid.UUID,
    statement: str,
    questions: list[str],
    sources: list[str],
    terms: list[str],
    exclude: list[str],
    limit: int,
    months_back: int,
    billing_user_id: uuid.UUID | None,
    runtime_settings: dict[str, Any],
) -> dict[str, Any]:
    """调研检索（见 services/literature/survey_search.py）：写查询 → 各来源同时按相关度
    查 → 合并排序取前 N → 入库。全程不带着数据库事务出网。"""
    state = ctx.checkpoint.get("survey_search")
    state = dict(state) if isinstance(state, dict) else {}
    queries = [str(q) for q in (state.get("queries") or []) if str(q).strip()]
    if not queries:  # 重试时沿用上次写好的查询，不再调模型
        queries, plan_error = await survey_search.plan_queries(
            ctx.llm,
            statement=statement,
            questions=questions,
            keywords=terms,
            user_id=billing_user_id,
            project_id=ctx.run.project_id,
            library_id=library_id,
            voyage_id=ctx.run.id,
        )
        state = {"queries": queries, "plan_error": plan_error}
        ctx.checkpoint["survey_search"] = state
    await ctx.log(f"检索查询 {len(queries)} 条：" + "；".join(queries))

    clients = {"arxiv": get_arxiv_client, "openalex": get_openalex_client}
    adapters: dict[str, Any] = {}
    for source_id in sources:
        if source_id in clients and not (runtime_settings.get("provider_keys") or {}).get(
            source_id
        ):
            adapters[source_id] = literature_sources.get_source(
                source_id, client=clients[source_id]()
            )
        else:
            adapters[source_id] = literature_sources.search_adapter(source_id, runtime_settings)
    result = await survey_search.collect(
        adapters, queries, limit=limit, months_back=months_back, now=now, exclude=exclude
    )
    query_log = [log.as_dict() for log in result.logs]
    fetched_total = sum(result.fetched.values())
    errored = {e["source"] for e in result.errors}
    if fetched_total == 0 and sources and all(s in errored for s in sources):
        detail = "; ".join(f"{e['source']}: {e['error']}" for e in result.errors)
        raise SourcesUnreachableError(detail[:500])

    new_papers, source_latest_at = await _insert_entries(
        library_id,
        [(cand.entry, _entry_source(cand.entry, cand.sources)) for cand in result.selected],
    )
    error_of = {e["source"]: e["error"] for e in result.errors}
    for source_id in sources:
        await ctx.log(
            f"{source_id}：返回 {result.fetched.get(source_id, 0)} 条，"
            f"选中 {result.selected_by_source.get(source_id, 0)} 篇"
            + (f"，出错：{error_of[source_id]}" if source_id in error_of else "")
        )

    # 提示的中文原文与 code + 参数一一对应（core/texts.py）：调研页按界面语言渲染
    notes: list[dict[str, Any]] = []
    if fetched_total == 0:
        notes.append(coded("survey.note.no_results"))
    if state.get("plan_error"):
        notes.append(coded("survey.note.query_plan_failed", error=str(state["plan_error"])))
    notes.extend(
        coded("survey.note.source_failed", source=str(e["source"]), error=str(e["error"]))
        for e in result.errors
    )
    messages = [render(note, lang="zh") or "" for note in notes]
    foundation_since = now - timedelta(days=365 * survey_search.FOUNDATION_YEARS)
    diagnostics = {
        "strategy": "survey",
        "source": ",".join(sources) if sources else "none",
        "source_fetched": fetched_total,  # 各来源返回的条数之和（去重前）
        "prescreened": result.unique,  # 去重后的候选
        "query_found": result.unique,
        "selected": len(result.selected),  # 取进来筛选的
        "inserted": len(new_papers),  # 其中库里原来没有的
        "window_since": foundation_since.isoformat(),
        "recent_since": (now - timedelta(days=30 * max(1, months_back))).isoformat(),
        "source_latest_at": source_latest_at,
        "cap_hit": result.unique > limit,
        "status": "warning" if messages else "ok",
        "messages": messages,
        "message_codes": notes,
        "source_errors": result.errors,
        # 查过但一条没回的来源也记 0：不记的话界面上像是根本没查过它
        "source_counts": dict(result.fetched),
        "source_selected": result.selected_by_source,
        "queries": query_log,
    }
    ctx.checkpoint["ingest_search_stats"] = diagnostics
    ctx.checkpoint["watermark_candidate"] = now.isoformat()
    return {
        "source": diagnostics["source"],
        "strategy": "survey",
        "found": result.unique,
        "fetched": fetched_total,
        "selected": len(result.selected),
        "inserted": len(new_papers),
        "new_papers": _paper_brief(new_papers),
        "window_since": diagnostics["window_since"],
        "mode": _mode(ctx),
        "source_latest_at": source_latest_at,
        "diagnostic_status": diagnostics["status"],
        "diagnostic_messages": messages,
        # 每一次请求：哪个来源、发的什么查询、怎么排的、时间窗、回了几条
        "queries": query_log,
        "source_counts": diagnostics["source_counts"],
        "source_selected": result.selected_by_source,
    }


@register("wiki.search_candidates")
async def search_candidates(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    knobs = _knobs(ctx)
    now = utcnow()
    mode = _mode(ctx)
    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for project: {ctx.run.project_id}")
        # P8a：收录配置读库自身 definition（不再读起源课题 project.definition）
        definition = library_definition(library)
        direction_query = build_direction_query(definition, library.name)
        keywords_def = definition.get("keywords") or {}
        # 分类只认库自己的 definition：没配就不带分类过滤，走纯关键词检索。
        # 以前这里回退默认 cs.* 三件套——非 CS 的库会被静默灌进计算机论文（#720 A4）。
        categories = list(keywords_def.get("arxiv_categories") or [])
        # 这个库从哪些源取文献。没配 = 只用 arXiv：存量库行为一字不变，
        # 而新库可以选 PubMed / Crossref / Europe PMC——一个做结构、做临床的人
        # 不该被迫先回答「你的 arXiv 分类是什么」，他的领域在 arXiv 上根本没有对应。
        sources = _configured_sources(keywords_def)
        include = list(keywords_def.get("include") or [])
        # 排除词与包括词不同：包括词配窄了会让库悄无声息收不到东西，所以同步时不拿它筛；
        # 排除词是用户明确说「我不要这个」，漏掉它反而是失职，三条路径一律生效。
        exclude = list(keywords_def.get("exclude") or [])

        if _unlimited(knobs):
            limit = _UNLIMITED_SENTINEL  # 窗口内全量抓取（哨兵防失控）
        else:
            # 「最大检索篇数」就是检索上限本身。以前是 min(200, max_papers*3)，填 150
            # 实际会检索 200——旋钮名和行为对不上，用户按名字调参就调不准。
            limit = max(1, min(_MAX_CANDIDATES_CAP, int(knobs["max_papers"])))

        # —— 增量同步：候选一律来自每日论文池，不访问 arXiv ——
        # arXiv 检索是限流的主要来源（生产上三个库同步就是死在这个调用的 429 上），
        # 而每日推送本来就每天把新论文抓进内容池了，同一批论文没有理由抓第二遍。
        if mode == "incremental":
            # 本库的源分两类（#821）：能供日更的（arXiv、PubMed）从每日池里取，池里
            # 只拿它们带来的条目；不能日更的（OpenAlex、Crossref……）按上次同步以来的
            # 窗口直接检索。以前不分：整池排序，选了 OpenAlex 的库从来不会去问 OpenAlex。
            daily_capable = {
                sid
                for sid, _ in literature_sources.sources_with_capability(
                    "fetch_new", clients={"arxiv": get_arxiv_client()}
                )
            }
            pool_sources = [s for s in sources if s in daily_capable]
            search_sources = [s for s in sources if s not in daily_capable]
            messages: list[str] = []
            if pool_sources:
                feed = await _collect_from_daily_feed(
                    ctx,
                    session,
                    library=library,
                    direction=direction_query,
                    exclude=exclude,
                    limit=limit,
                    sources=pool_sources,
                )
                if int(feed["feed_total"]) == 0:
                    messages.append(
                        f"每日论文池里没有来自 {'、'.join(pool_sources)} 的条目；"
                        "请检查每日订阅与抓取任务。"
                    )
                elif feed.get("feed_latest_date") is None:
                    messages.append("未能确认每日论文池的最新公告时间。")
            else:
                # 本库没有能日更的源：不碰池子，但结果形状与走过池子时一致，
                # 运行台与调用方不必为这一种情况另写分支
                feed = {
                    "feed_total": 0,
                    "feed_other_sources": 0,
                    "feed_scope": None,
                    "skipped_previously_rejected": 0,
                    "feed_since": None,
                    "excluded_by_terms": 0,
                    "feed_ranked": False,
                    "after_vector_rank": 0,
                    "already_in_library": 0,
                    "selected": [],
                    "feed_latest_date": None,
                }
            new_papers = feed.pop("selected")

            search_fetched = 0
            search_inserted = 0
            if search_sources:
                if not include:
                    messages.append(
                        f"{'、'.join(search_sources)} 没有每日新增，要靠关键词检索；"
                        "本库没有配置「包括关键词」，这次没有检索它们。"
                    )
                else:
                    last_run = _parse_iso(
                        ((library.ingest_state or {}).get("last_run") or {}).get("finished_at")
                    )
                    window_since = last_run or (now - timedelta(days=30))
                    arxiv_ids, dois, titles = await _existing_keys(session, library.id)
                    inserter = _LibraryInserter(
                        session,
                        library.id,
                        arxiv_ids=arxiv_ids,
                        dois=dois,
                        titles=titles,
                        rejected=rejected_paper_ids(library),
                    )
                    errors: list[str] = []
                    search_fetched = await _search_generic_sources(
                        inserter,
                        source_ids=search_sources,
                        terms=include,
                        since=window_since,
                        until=now,
                        limit=limit,
                        errors=errors,
                    )
                    search_inserted = len(inserter.new_papers)
                    new_papers = [*new_papers, *inserter.new_papers]
                    messages.extend(f"数据源失败——{e}" for e in errors)
            await session.flush()
            brief = _paper_brief(new_papers)
            diagnostics = {
                # 真的用了哪些渠道：日更池（及其中的源）与直接检索的源分开写
                "source": ",".join(
                    ([f"daily_feed({'+'.join(pool_sources)})"] if pool_sources else [])
                    + search_sources
                )
                or "none",
                "source_fetched": int(feed["feed_total"]) + search_fetched,
                "prescreened": int(feed["after_vector_rank"]) + search_fetched,
                "inserted": len(new_papers),
                "source_latest_at": feed.get("feed_latest_date"),
                "status": "warning" if messages else "ok",
                "messages": messages,
                "searched_sources": search_sources,
                "search_fetched": search_fetched,
                "search_inserted": search_inserted,
                **feed,
            }
            ctx.checkpoint["ingest_search_stats"] = diagnostics
            await session.commit()
            ctx.checkpoint["watermark_candidate"] = now.isoformat()
            if pool_sources:
                await ctx.log(
                    f"每日池（{'、'.join(pool_sources)}）{feed['feed_total']} 篇"
                    f" → 粗排取 {feed['after_vector_rank']}"
                    f" → 已在库 {feed['already_in_library']}"
                    f" → 送打分 {len(new_papers) - search_inserted}"
                )
            if search_sources and include:
                await ctx.log(
                    f"检索 {'、'.join(search_sources)} {search_fetched} 篇 → 新增 {search_inserted}"
                )
            return {
                "source": diagnostics["source"],
                "mode": mode,
                "inserted": len(new_papers),
                "new_papers": brief,
                "source_latest_at": diagnostics["source_latest_at"],
                "diagnostic_status": diagnostics["status"],
                "diagnostic_messages": messages,
                # 运行台的小结读这几项区分「从池里取」与「直接检索」（#821）
                "searched_sources": search_sources,
                "search_fetched": search_fetched,
                "search_inserted": search_inserted,
                **feed,
            }

        # —— 检索模式：按库的来源检索（每日池只有当天公告、没有历史，回填不了）——
        # 查询词优先用本次指定的；没指定就退回库配置里的「包括关键词」
        params = _params(ctx)
        terms = [t for t in (params.get("query_terms") or []) if str(t).strip()] or include
        if params.get("strategy") == "survey" and (terms or definition.get("statement")):
            # 调研检索（「研究」发起的）：按相关度、多条查询、各来源同时查。
            # 出网之前把这个会话收掉——下面要等模型和几个来源，不该占着连接
            survey_args = {
                "library_id": library.id,
                "statement": str(definition.get("statement") or library.name or ""),
                "questions": [str(q) for q in (definition.get("questions") or [])],
                "sources": sources,
                "terms": [str(t) for t in terms],
                "exclude": [str(t) for t in exclude],
                "limit": limit,
                "months_back": int(knobs["months_back"]),
                "billing_user_id": _ingest_billing_owner(library),
                "runtime_settings": await literature_settings.get_runtime_settings(session),
            }
            await session.commit()
            return await _survey_search(ctx, now=now, **survey_args)
        days = TIME_RANGE_DAYS.get(str(params.get("time_range") or ""))
        if not categories and not terms:
            # 关键词、分类两头都空：查询会退化成「窗口内全 arXiv」的无界抓取，
            # 那不是用户想要的库，是灾难。如实停下并把该配什么讲清楚。
            messages = [
                "文献库没有配置检索关键词，也没有指定 arXiv 分类，本次未执行检索。"
                "请在收录设置里补充「包括关键词」或分类后重试。"
            ]
            window = timedelta(days=days or 30 * int(knobs["months_back"]))
            window_since = (now - window).isoformat()
            diagnostics = {
                "source": "arxiv",
                "source_fetched": 0,
                "prescreened": 0,
                "query_found": 0,
                "inserted": 0,
                "window_since": window_since,
                "source_latest_at": None,
                "cap_hit": False,
                "status": "warning",
                "messages": messages,
            }
            ctx.checkpoint["ingest_search_stats"] = diagnostics
            ctx.checkpoint["watermark_candidate"] = now.isoformat()
            await ctx.log(messages[0], level="warning")
            return {
                "source": "arxiv",
                "found": 0,
                "inserted": 0,
                "new_papers": [],
                "window_since": window_since,
                "mode": mode,
                "source_latest_at": None,
                "diagnostic_status": "warning",
                "diagnostic_messages": messages,
            }
        query_signature = hashlib.sha256(
            json.dumps(
                {
                    "categories": categories,
                    "terms": terms,
                    "exclude": exclude,
                    "days": days,
                    "months_back": int(knobs["months_back"]),
                    "limit": limit,
                    "sources": sources,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        resume = ctx.checkpoint.get("arxiv_search_resume") or {}
        if resume.get("query_signature") == query_signature and not resume.get("done"):
            since = _parse_iso(resume.get("since")) or (
                now - timedelta(days=days or 30 * int(knobs["months_back"]))
            )
            until = _parse_iso(resume.get("until")) or now
            next_start = max(0, int(resume.get("next_start") or 0))
            fetched_total = max(0, int(resume.get("fetched") or 0))
            inserted_total = max(0, int(resume.get("inserted") or 0))
            source_latest_at = resume.get("source_latest_at")
            # 清单也要跨续跑累计。只留 id+title 且有条数上限，带着走很便宜；
            # 不带的话，续跑那一轮的 observation 会写着「新增 101 篇」却只列出最后
            # 一页的 1 篇——数字和清单当场打架，看的人只能怀疑是不是漏了 100 篇。
            brief_acc = [
                dict(item) for item in (resume.get("brief") or []) if isinstance(item, dict)
            ]
        else:
            since = now - timedelta(days=days or 30 * int(knobs["months_back"]))
            until = now
            next_start = 0
            fetched_total = 0
            inserted_total = 0
            source_latest_at = None
            brief_acc = []
        # 本次哪些源失败了。收集起来进诊断——静默少一个源，表现是库收不到东西
        # 而界面上毫无线索
        source_errors: list[str] = []
        # 同一批失败的结构化版本 [{source, error}]，和每个源各拿到几条：随诊断落进
        # checkpoint。只有一句话的版本时，上层没法判断「是不是每个来源都连不上」
        source_failures: list[dict[str, str]] = []
        source_counts: dict[str, int] = {}
        if fetched_total and "arxiv" in sources:
            source_counts["arxiv"] = fetched_total  # 续跑：之前几页都是 arXiv 的
        arxiv_error: Exception | None = None
        other_sources = [s for s in sources if s != "arxiv"]

        def _checkpoint(*, done: bool) -> dict[str, Any]:
            return {
                "query_signature": query_signature,
                "since": since.isoformat(),
                "until": until.isoformat(),
                "next_start": next_start,
                "limit": limit,
                "fetched": fetched_total,
                "inserted": inserted_total,
                "source_latest_at": source_latest_at,
                "brief": brief_acc,
                "done": done,
            }

        async def _persist_checkpoint(*, done: bool) -> None:
            ctx.checkpoint["arxiv_search_resume"] = _checkpoint(done=done)
            await session.execute(
                update(VoyageRun)
                .where(VoyageRun.id == ctx.run.id)
                .values(checkpoint=dict(ctx.checkpoint))
            )
            await session.commit()

        # Persist the fixed time window before the first HTTP call. If page 1 is rate-limited,
        # resume still uses the exact same result set instead of moving "until" forward.
        await _persist_checkpoint(done=False)

        arxiv_ids, dois, titles = await _existing_keys(session, library.id)
        inserter = _LibraryInserter(
            session, library.id, arxiv_ids=arxiv_ids, dois=dois, titles=titles
        )
        new_papers = inserter.new_papers

        async def _try_insert(entry: dict[str, Any], source: str) -> bool:
            return await inserter.insert(entry, source)

        # 经源注册表取 arXiv 适配器；get_arxiv_client 模块属性保留为客户端注入缝。
        # arXiv 单独一条路径而不是和别的源一起走通用 search：它有分页 + 断点续跑
        # （429 是生产上最常见的失败，续跑靠 checkpoint 里的 next_start），
        # 通用 search 一次要完不具备这个能力。
        if "arxiv" in sources:
            arxiv = literature_sources.require_source("arxiv", client=get_arxiv_client())
        # 「最大检索篇数」是这次检索的总上限，几个源分着用（#821）。以前 arXiv 一个源就
        # 用满上限、别的源再各拿一份，填 30 实际进来 45 篇——旋钮名和行为对不上，
        # 打分的钱也跟着超。能真正检索的源才参与分配：别的源没有关键词就检索不了。
        searchable = [s for s in sources if s == "arxiv" or terms]
        share = max(1, limit // max(1, len(searchable)))
        arxiv_limit = limit if len(searchable) <= 1 else share
        generic_limit = limit - (arxiv_limit if "arxiv" in searchable else 0)
        while "arxiv" in sources and next_start < arxiv_limit:
            # 页大小问客户端要，别写死：下面拿 len(entries) < page_size 判末页，
            # 一旦要的比客户端肯给的多，第一页就会被误判成末页，搜索静默截断。
            page_size = min(arxiv.page_size, arxiv_limit - next_start)
            try:
                entries = await arxiv.search_page(
                    categories=categories,
                    keywords=terms,
                    exclude=exclude,
                    since=since,
                    until=until,
                    start=next_start,
                    limit=page_size,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 见下
                # arXiv 失败（限流最常见）而库还配了别的来源：先记下，去查别的来源。
                # 以前这里直接让整步失败——OpenAlex 明明能返回一百篇，一次 arXiv 的
                # 429 就让整次检索停下。别的来源也什么都没拿到时再原样抛出（见后面），
                # 断点还在，重试会从这一页接着来。
                if not (other_sources and terms):
                    raise
                logger.warning("arXiv search failed; continuing with other sources", exc_info=True)
                arxiv_error = e
                break
            if not entries:
                await _persist_checkpoint(done=True)
                break
            inserted_page = 0
            for entry in entries:
                if await _try_insert(entry, "arxiv"):
                    inserted_page += 1
            await session.flush()
            fetched_total += len(entries)
            source_counts["arxiv"] = source_counts.get("arxiv", 0) + len(entries)
            inserted_total += inserted_page
            next_start += len(entries)
            if inserted_page:
                brief_acc.extend(_paper_brief(new_papers[-inserted_page:]))
                del brief_acc[_OBS_LIST_CAP:]
            page_latest = _latest_source_date(entries)
            if page_latest and (source_latest_at is None or page_latest > source_latest_at):
                source_latest_at = page_latest
            done = len(entries) < page_size or next_start >= arxiv_limit
            # Paper rows/memberships and next_start are committed atomically. A later 429 can
            # therefore resume at the next page without losing or replaying this page.
            await _persist_checkpoint(done=done)
            if done:
                break

        # —— arXiv 以外的源：走注册表的通用 search ——
        if other_sources and not terms:
            # 以前这里静默跳过：选了 arXiv 分类 + PubMed、没填关键词的库，PubMed
            # 一篇都不会去查，界面上看不出来（arXiv 能只按分类检索，别的源不能）
            source_errors.append(
                f"{'、'.join(other_sources)}：没有检索关键词，只按 arXiv 分类检索了 arXiv"
            )
        before = len(new_papers)
        fetched_total += await _search_generic_sources(
            inserter,
            source_ids=other_sources,
            terms=terms,
            since=since,
            until=until,
            limit=max(1, generic_limit),
            errors=source_errors,
            failures=source_failures,
            counts=source_counts,
            runtime_settings=await literature_settings.get_runtime_settings(session),
        )
        if arxiv_error is not None:
            if fetched_total == 0:
                # 别的来源也一篇没拿到：这一步就是没做成。原样抛出 arXiv 的错误，
                # 由引擎按它的性质重试；不落「完成」的断点
                raise arxiv_error
            source_errors.append(f"arxiv：{type(arxiv_error).__name__}（已用其他来源的结果继续）")
            source_failures.append(
                {"source": "arxiv", "error": f"{type(arxiv_error).__name__}: {arxiv_error}"[:300]}
            )
        inserted_here = len(new_papers) - before
        inserted_total += inserted_here
        if inserted_here:
            brief_acc.extend(_paper_brief(new_papers[-inserted_here:]))
            del brief_acc[_OBS_LIST_CAP:]
        # 提交。以前只有 arXiv 的分页循环会提交（每页落一次断点），别的源插完只 flush——
        # 会话随后关闭即回滚：没选 arXiv 的库（PubMed、Crossref、OpenAlex……）检索结果
        # 报着「新增 17 篇」，库里一篇都没有，后面的打分步骤处理 0 篇（#821，真实建库
        # 里发现）。走到这里 arXiv 那部分已经完成，断点记为 done。
        await _persist_checkpoint(done=True)

        brief = brief_acc

    messages: list[str] = []
    source_fetched = fetched_total
    cap_hit = fetched_total >= limit
    if source_fetched == 0:
        messages.append("本次所有数据源均返回 0 篇；请复查检索配置、源站状态和时间窗口。")
    if cap_hit:
        messages.append(f"检索达到 {limit} 篇上限，窗口内可能仍有未抓取候选。")
    # 源失败要说破：「这个源没装/挂了」和「这个源今天没有结果」必须可区分，
    # 否则库一直收不到东西而界面上看不出原因
    messages.extend(f"数据源失败——{e}" for e in source_errors)
    if source_latest_at is None:
        messages.append("未能从返回结果确认数据源最新公告时间。")
    diagnostics = {
        # 本次真的用了哪些源。写死 "arxiv" 的话，选了 PubMed 的库在运行台上
        # 看到的仍是「来源：arxiv」——配置生效了，界面却说没有
        "source": ",".join(sources) if sources else "none",
        "source_fetched": source_fetched,
        "prescreened": fetched_total,
        "query_found": fetched_total,
        "inserted": inserted_total,
        "window_since": since.isoformat(),
        "source_latest_at": source_latest_at,
        "cap_hit": cap_hit,
        "status": "warning" if messages else "ok",
        "messages": messages,
        # 哪些来源失败了 [{source, error}]、每个来源各拿到几条
        "source_errors": source_failures,
        "source_counts": source_counts,
    }
    ctx.checkpoint["ingest_search_stats"] = diagnostics
    # 新水位线 = 本次检索时刻，由最后一步 wiki.update_watermark 落库
    ctx.checkpoint["watermark_candidate"] = now.isoformat()
    return {
        # 与 diagnostics 同口径：写死 "arxiv" 的话，选了 PubMed 的库照样显示 arxiv
        "source": diagnostics["source"],
        "found": fetched_total,
        "inserted": inserted_total,
        "new_papers": brief,
        "window_since": since.isoformat(),
        "mode": mode,
        "source_latest_at": source_latest_at,
        "diagnostic_status": diagnostics["status"],
        "diagnostic_messages": messages,
    }


# ---- 2. 引文雪球（Semantic Scholar） ----


def _anchor_ref(anchor: dict[str, Any]) -> str | None:
    """锚点 → S2 引用写法：arXiv 编号优先，其次 DOI、PMID；都没有返回 None。"""
    if anchor.get("arxiv_id"):
        return semantic_scholar_ref("arxiv", normalize_arxiv_id(str(anchor["arxiv_id"])))
    if anchor.get("doi"):
        return semantic_scholar_ref("doi", str(anchor["doi"]).strip())
    if anchor.get("pmid"):
        return semantic_scholar_ref("pmid", str(anchor["pmid"]).strip())
    return None


@register("wiki.snowball")
async def snowball(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    knobs = _knobs(ctx)
    depth = max(0, min(2, int(knobs["snowball_depth"])))
    if depth == 0:
        return {"skipped": True, "reason": "snowball_depth=0"}

    s2 = literature_sources.require_source("semantic", client=get_s2_client())
    failed: list[dict[str, str]] = []
    new_papers: list[Paper] = []
    inserted = 0
    # 最大化模式：扩展新增篇数同样放开（哨兵防失控）；种子广度（锚点+最新 10 篇候选、
    # 下一层 frontier 取 10）仍为固定设计常量，控制的是 S2 API 调用量而非入库篇数
    max_new = _UNLIMITED_SENTINEL if _unlimited(knobs) else int(knobs["max_papers"]) * 2

    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for project: {ctx.run.project_id}")
        definition = library_definition(library)
        # 种子是 Semantic Scholar 的引用写法（arXiv:… / DOI:… / PMID:…）。以前只收 arXiv
        # 编号：填 DOI 或 PMID 的锚点、以及没有 arXiv 号的候选论文一律不参与扩展——
        # 非 CS 的库等于没有引用扩展（#821）。
        anchors = [
            ref
            for a in (definition.get("anchor_papers") or [])
            if isinstance(a, dict) and (ref := _anchor_ref(a))
        ]
        candidate_rows = (
            await session.execute(
                select(Paper.arxiv_id, Paper.doi)
                .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
                .where(
                    LibraryPaper.library_id == library.id,
                    LibraryPaper.status == "candidate",
                    or_(Paper.arxiv_id.is_not(None), Paper.doi.is_not(None)),
                )
                .order_by(Paper.published_at.desc().nulls_last())
                .limit(10)
            )
        ).all()
        candidate_refs = [
            semantic_scholar_ref("arxiv", aid) if aid else semantic_scholar_ref("doi", doi)
            for aid, doi in candidate_rows
        ]
        frontier: list[str] = list(dict.fromkeys(anchors + candidate_refs))
        arxiv_ids, dois, titles = await _existing_keys(session, library.id)
        processed_seeds = 0

        for _level in range(depth):
            next_frontier: list[str] = []
            for seed in frontier:
                if inserted >= max_new:
                    break
                processed_seeds += 1
                try:
                    # snowball 能力 = 参考文献 + 施引文献的合并清单（顺序同旧拼接）
                    expanded = await s2.snowball(seed)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — 单个种子失败不打断批处理
                    failed.append({"id": seed, "error": f"{type(e).__name__}: {e}"})
                    continue
                for item in expanded:
                    if inserted >= max_new:
                        break
                    ext = item.get("externalIds") or {}
                    aid = normalize_arxiv_id(str(ext["ArXiv"])) if ext.get("ArXiv") else None
                    doi = str(ext.get("DOI")).lower() if ext.get("DOI") else None
                    title = (item.get("title") or "").strip()
                    if not title or title.lower() in titles:
                        continue
                    if (aid and aid in arxiv_ids) or (doi and doi in dois):
                        continue
                    authors = [
                        {"name": a.get("name")}
                        for a in (item.get("authors") or [])
                        if a.get("name")
                    ] or None

                    def make_paper(
                        item: dict[str, Any] = item,
                        ext: dict[str, Any] = ext,
                        aid: str | None = aid,
                        title: str = title,
                        authors: list[Any] | None = authors,
                    ) -> Paper:
                        return new_paper(
                            source="semantic_scholar",
                            arxiv_id=aid,
                            doi=ext.get("DOI"),
                            external_ids={
                                k: v
                                for k, v in (
                                    ("s2", item.get("paperId")),
                                    ("arxiv", aid),
                                    ("doi", ext.get("DOI")),
                                )
                                if v
                            },
                            title=title,
                            authors=authors,
                            abstract=item.get("abstract"),
                            year=item.get("year"),
                            venue=item.get("venue") or None,
                            url=item.get("url"),
                            published_at=_parse_iso(item.get("publicationDate")),
                        )

                    paper, conflict = await _insert_pooled_with_retry(
                        session,
                        library_id=library.id,
                        make_paper=make_paper,
                        arxiv_id=aid,
                        doi=doi,
                        title=title,
                        year=item.get("year"),
                        authors=authors,
                    )
                    if conflict is not None:
                        failed.append({"id": title[:80], "error": conflict})
                    titles.add(title.lower())
                    if aid:
                        arxiv_ids.add(aid)
                    if doi:
                        dois.add(doi)
                    # 下一层用 S2 自己的 paperId：任何学科的论文都有，不再只扩展有 arXiv 号的
                    if item.get("paperId"):
                        next_frontier.append(str(item["paperId"]))
                    elif aid:
                        next_frontier.append(semantic_scholar_ref("arxiv", aid))
                    if paper is None:
                        continue
                    new_papers.append(paper)
                    inserted += 1
            frontier = next_frontier[:10]
            if not frontier:
                break
        await session.flush()  # 拿到新论文 id，供 observation 清单
        brief = _paper_brief(new_papers)
        await session.commit()

    ctx.checkpoint["ingest_snowball_inserted"] = (
        int(ctx.checkpoint.get("ingest_snowball_inserted") or 0) + inserted
    )
    ctx.checkpoint["ingest_search_stats"] = {
        "source": "semantic_scholar",
        "source_fetched": inserted,
        "prescreened": inserted,
        # 插入量由 ingest_snowball_inserted 统一计数，避免简报中重复相加。
        "inserted": 0,
        "source_latest_at": None,
        "status": "warning" if failed else "ok",
        "messages": [f"Semantic Scholar 扩展有 {len(failed)} 个种子失败。"] if failed else [],
    }
    return {
        "depth": depth,
        "processed": processed_seeds,
        "inserted": inserted,
        "new_papers": brief,
        "failed": failed,
    }


# ---- 3. 相关性打分（LLM stage=relevance） ----


@register("wiki.score_relevance")
async def score_relevance(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    return await _score_candidates(ctx)


async def _score_candidates(ctx: ActionContext) -> dict[str, Any]:
    """给库里所有还是候选的论文打相关性分（打分步骤和按引用扩展之后的补筛共用）。"""
    knobs = _knobs(ctx)
    threshold = float(knobs["relevance_threshold"])

    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for project: {ctx.run.project_id}")
        # 稀疏 definition 容忍：rubric / questions 缺失时 prompt 只用 statement
        context_text = build_relevance_context(library_definition(library), library.name)
        billing_user_id = _ingest_billing_owner(library)

        # 幂等断点：只取仍是 candidate 的成员行（已打分的不重复调 LLM）。外层只查 id，
        # 每篇打分在各自独立 session 内重新加载，避免多任务共享一个 AsyncSession。
        rows = (
            await session.execute(
                select(LibraryPaper.id, LibraryPaper.paper_id)
                .join(Paper, Paper.id == LibraryPaper.paper_id)
                .where(
                    LibraryPaper.library_id == library.id,
                    LibraryPaper.status == "candidate",
                )
                .order_by(Paper.published_at.desc().nulls_last(), LibraryPaper.created_at)
                # 最大化模式打分不截断（全部 candidate 逐篇打分，哨兵防失控）
                .limit(_UNLIMITED_SENTINEL if _unlimited(knobs) else _MAX_CANDIDATES_CAP)
            )
        ).all()
        membership_ids = [mid for mid, _ in rows]
        paper_ids = [pid for _, pid in rows]

    guidance = ctx.workflow_guidance("wiki.score_relevance")
    total = len(membership_ids)
    progress = {"n": 0}
    project_id = ctx.run.project_id

    async def score_one(membership_id: uuid.UUID) -> dict[str, Any] | None:
        """单篇打分：独立 session 重新加载 → 共享打分服务写字段 → 状态转移 → 自行 commit。"""
        async with get_sessionmaker()() as session:
            membership = await session.get(LibraryPaper, membership_id)
            if membership is None or membership.status != "candidate":
                return None  # 竞态/已处理：幂等跳过（正常流不会命中）
            paper = await session.get(Paper, membership.paper_id)
            if paper is None:
                return None
            progress["n"] += 1
            await ctx.log(f"相关性打分 {progress['n']}/{total}：{paper.title[:60]}")
            scored = await score_paper_relevance(
                paper,
                membership,
                context_text=context_text,
                llm=ctx.llm,
                extra_guidance=guidance,
                user_id=billing_user_id,
                project_id=project_id,
                voyage_id=ctx.run.id,
            )
            score = scored.score
            membership.relevance_reason = scored.reason
            passed = score >= threshold
            if passed:
                membership.status = "scored"
                membership.trash_reason = None
            else:
                # 相关性不够的直接删掉成员行，不进回收站——自动淘汰每天上百篇，堆在
                # 回收站里没人会去看，还把「用户手动删的」淹没掉。论文本体留在内容池
                # （每日池仍引用着它），孤儿清理会在它彻底没人引用时回收。
                await delete_membership_hard(session, membership)
            # 逐篇 commit：worker 中途被杀后按 status 断点续跑，不重复打分
            await session.commit()
            return {
                "id": str(paper.id),
                "title": paper.title,
                "score": score,
                "passed": passed,
                "reason": scored.reason,
            }

    results = await _gather_bounded(_LLM_CONCURRENCY, [score_one(mid) for mid in membership_ids])
    _reraise_if_cancelled(results)  # worker 被杀须上抛，不当作单篇失败
    # 没打成的在这一批最后再试一次（模型偶发的超时、过载多半第二次就好）。全军覆没
    # 就不试了：那是模型连不上，留给下面原样抛出、由引擎按错误性质重试
    retry_at = [i for i, r in enumerate(results) if isinstance(r, Exception)]
    retried = 0
    if retry_at and len(retry_at) < len(results):
        retried = len(retry_at)
        progress["n"] -= retried
        again = await _gather_bounded(
            _LLM_CONCURRENCY, [score_one(membership_ids[i]) for i in retry_at]
        )
        _reraise_if_cancelled(again)
        for i, outcome in zip(retry_at, again, strict=True):
            results[i] = outcome

    # gather 后统一汇总（顺序按查询顺序，稳定；不在并发任务里改 ctx.checkpoint）
    succeeded = 0
    excluded = 0
    failed: list[dict[str, str]] = []
    scored_ids: list[str] = []
    rejected_ids: list[str] = []
    digest_excluded: list[dict[str, Any]] = []
    scored_brief: list[dict[str, Any]] = []
    first_error: BaseException | None = None
    for paper_id, result in zip(paper_ids, results, strict=True):
        if isinstance(result, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(result).__name__}: {result}"})
            first_error = first_error or result
            continue
        if result is None:
            continue
        succeeded += 1
        scored_ids.append(result["id"])
        if not result["passed"]:
            excluded += 1
            rejected_ids.append(result["id"])
            digest_excluded.append(
                {
                    "paper_id": result["id"],
                    "title": result["title"],
                    "relevance_score": result["score"],
                    "reason": result["reason"],
                }
            )
        if len(scored_brief) < _OBS_LIST_CAP:
            scored_brief.append(result)

    if first_error is not None and succeeded == 0:
        # 一篇都没打成（模型连不上、密钥失效……）：这一步就是没做成，原样抛出让引擎按
        # 错误的性质处理（临时故障会自动重试）。单篇失败隔离是为了「个别论文出错不拖累
        # 整批」，不是为了让一次全军覆没的打分显示成通过——实测模型网关断开时，整条
        # 检索任务一路「完成」，库里 20 篇候选一篇没筛，界面上看不出任何问题。
        # 候选都还在 candidate 状态，重试会从头再打。
        raise first_error
    # 成员行删掉之后，去重集合就挡不住它们了：而 since_last 的扫描窗口和上次同步那天
    # 是重叠的，不记一笔的话今天淘汰的几百篇明天会再花一次 LLM。所以在库上留一份
    # 「判过且没通过」的名单（只存 id，有上限，够覆盖重叠窗口即可）。
    if rejected_ids:
        async with get_sessionmaker()() as session:
            library = await _resolve_library(session, ctx)
            if library is not None:
                remember_rejected(library, rejected_ids)
                await session.commit()

    # 步内进度记入 checkpoint（审计用；幂等本身靠 Paper.status）
    ctx.checkpoint["scored_ids"] = list(ctx.checkpoint.get("scored_ids") or []) + scored_ids
    previous_excluded = {
        str(item.get("paper_id")): item
        for item in (ctx.checkpoint.get("digest_excluded_papers") or [])
        if isinstance(item, dict) and item.get("paper_id")
    }
    previous_excluded.update({item["paper_id"]: item for item in digest_excluded})
    ctx.checkpoint["digest_excluded_papers"] = list(previous_excluded.values())
    return {
        "processed": len(scored_ids) + len(failed),
        "succeeded": succeeded,
        "excluded": excluded,
        "threshold": threshold,
        "scored_papers": scored_brief,
        "failed": failed,
        "retried": retried,
    }


# ---- 3b. 按引用关系扩展（调研检索专用）：从最相关的几篇找它们共同引用的工作 ----

_EXPAND_SEEDS = 8


@register("wiki.expand_citations")
async def expand_citations(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    """第一遍筛选之后，从最相关的几篇出发沿引用关系再找一批候选，接着把它们也筛一遍。

    关键词检索找到的是「说法对得上」的论文；一个问题绕不开的奠基工作常常用的是另一套
    说法，但相关的论文都会引它。种子取这次筛出来分数最高的几篇，候选经 OpenAlex 的
    参考文献与施引文献取得（每篇都是来源的真实记录）。扩展失败不让任务失败。
    """
    knobs = _knobs(ctx)
    budget = max(10, min(60, int(knobs["max_papers"]) // 2))
    state = ctx.checkpoint.get("citation_expand")
    state = dict(state) if isinstance(state, dict) else {}
    if not state.get("done"):
        async with get_sessionmaker()() as session:
            library = await _resolve_library(session, ctx)
            if library is None:
                raise ValueError(f"library not found for run: {ctx.run.id}")
            library_id = library.id
            rows = (
                await session.execute(
                    select(Paper.doi, Paper.arxiv_id, Paper.title)
                    .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
                    .where(
                        LibraryPaper.library_id == library.id,
                        LibraryPaper.status.in_(PAPER_STATUS_GROUPS["library"]),
                        _scored_in_this_run(ctx),
                    )
                    .order_by(LibraryPaper.relevance_score.desc().nulls_last(), Paper.id)
                    .limit(_EXPAND_SEEDS)
                )
            ).all()
        seeds = [{"doi": doi, "arxiv_id": aid, "title": title} for doi, aid, title in rows]
        stats: dict[str, Any] = {"seeds": len(seeds), "candidates": 0}
        inserted: list[Paper] = []
        if seeds:
            openalex = literature_sources.require_source("openalex", client=get_openalex_client())
            entries, stats = await survey_search.expand_by_citations(openalex, seeds, limit=budget)
            inserted, _latest = await _insert_entries(
                library_id, [(e, _entry_source(e, {"openalex"})) for e in entries]
            )
        state = {"done": True, **stats, "inserted": len(inserted)}
        ctx.checkpoint["citation_expand"] = state
        search_stats = ctx.checkpoint.get("ingest_search_stats")
        if isinstance(search_stats, dict):
            search_stats = dict(search_stats)
            search_stats["expanded"] = state
            # 「取进来筛选的」总数要把这一批算上，界面上的「找到」才对得上
            search_stats["inserted"] = int(search_stats.get("inserted") or 0) + len(inserted)
            if state.get("error"):
                # 给调研页的提示：这一步没做成，论文只来自关键词检索
                note, note_i18n = say("survey.note.expand_failed", error=str(state["error"])[:120])
                search_stats["messages"] = [*(search_stats.get("messages") or []), note]
                if isinstance(search_stats.get("message_codes"), list):
                    search_stats["message_codes"] = [*search_stats["message_codes"], note_i18n]
            ctx.checkpoint["ingest_search_stats"] = search_stats
        await ctx.log(
            f"按引用关系扩展：{state.get('seeds', 0)} 篇种子 → 候选 {state.get('candidates', 0)}"
            f" → 新增 {len(inserted)}"
        )
    scored = await _score_candidates(ctx)
    return {
        "seeds": state.get("seeds", 0),
        "seeds_found": state.get("seeds_found", 0),
        "candidates": state.get("candidates", 0),
        "inserted": state.get("inserted", 0),
        # 不叫 "error"：引擎把带 error 的观察一律判成这一步失败，而扩展是锦上添花——
        # OpenAlex 限流（实测 429）时调研应当带着已筛好的论文继续，不是整个停下
        "expand_error": state.get("error"),
        "processed": scored["processed"],
        "succeeded": scored["succeeded"],
        "excluded": scored["excluded"],
        "scored_papers": scored["scored_papers"],
        "failed": scored["failed"],
    }


# ---- 4. 下载 PDF + 抽全文（PyMuPDF，失败降级 abstract） ----


def _compile_limit(knobs: dict[str, Any]) -> int:
    # 最大化模式：全部达标论文进入抽取/编译（compile_top_n/max_papers 被忽略，哨兵防失控）
    if _unlimited(knobs):
        return _UNLIMITED_SENTINEL
    return max(1, min(int(knobs["compile_top_n"]), int(knobs["max_papers"])))


async def _download_full_text(arxiv: Any, paper: Paper) -> tuple[Path, Path]:
    """下载一篇论文的 PDF 并抽出全文，返回 (pdf 路径, 文本路径)。"""
    content = await arxiv.download_pdf(paper.arxiv_id)
    pdf_path = save_pdf(str(paper.id), content)
    txt_path = await extract_full_text(str(paper.id), pdf_path)
    return pdf_path, txt_path


async def _backfill_published_dates(arxiv: Any, papers: list[Paper]) -> None:
    """发表日期回填：雪球/DOI 来源的论文只有年份，arXiv 能查到精确日期（时间线/趋势视图用）。

    只改内存对象，由调用方 commit；尽力而为，失败只记日志。
    """
    need_dates = [p for p in papers if p.published_at is None and p.arxiv_id]
    if not need_dates:
        return
    try:
        # 分批查（每批 100）：最大化模式下待回填论文可达数百上千，单次 id_list
        # 会超 URL 长度/arXiv 单请求上限
        entries = []
        for i in range(0, len(need_dates), 100):
            entries.extend(await arxiv.fetch_by_ids([p.arxiv_id for p in need_dates[i : i + 100]]))
        by_aid = {e.get("arxiv_id"): e for e in entries if e.get("arxiv_id")}
        for p in need_dates:
            entry = by_aid.get(p.arxiv_id)
            if entry:
                p.published_at = _parse_iso(entry.get("published"))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — 日期回填尽力而为
        logger.warning("published_at backfill failed", exc_info=True)


async def _fetch_one_paper(
    ctx: ActionContext,
    arxiv: Any,
    paper_id: uuid.UUID,
    membership_id: uuid.UUID,
    *,
    billing_user_id: uuid.UUID | None,
    affil_mode: str,
    library_id: uuid.UUID,
) -> dict[str, Any] | None:
    """单篇：独立 session 重新加载 → 取全文（限时）→ 机构 → 分段 → 候选图 → commit。

    成功后成员行变成 ``fetched``；不是 ``scored`` 的（已处理过，断点续跑）返回 None。
    """
    degraded = False
    failed: list[dict[str, str]] = []
    async with get_sessionmaker()() as session:
        membership = await session.get(LibraryPaper, membership_id)
        paper = await session.get(Paper, paper_id)
        if membership is None or paper is None or membership.status != "scored":
            return None  # 已处理过（断点续跑）：幂等跳过
        try:
            if paper.full_text_path is None and paper.arxiv_id:
                pdf_path, txt_path = await asyncio.wait_for(
                    _download_full_text(arxiv, paper), timeout=_PDF_TIME_BUDGET_S
                )
                paper.pdf_path = str(pdf_path)
                paper.full_text_path = str(txt_path)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 下载/抽取失败或超时：降级用摘要
            degraded = True
            failed.append({"id": str(paper.id), "error": f"{type(e).__name__}: {e}"})
        # 发表机构补充（高级检索用）：on_add 模式下优先 LLM 从全文标题页逐位作者解析
        # 机构（extract 内部已带失败兜底，返回 None 不写入）；on_compile 模式跳过该
        # 专门调用（改折叠进 wiki.compile）。失败不影响主流程
        if affil_mode == "on_add" and not paper.affiliations and paper.full_text_path:
            mapping = await extract_author_affiliations_llm(
                paper,
                llm=ctx.llm,
                user_id=billing_user_id,
                project_id=ctx.run.project_id,
                library_id=library_id,
                voyage_id=ctx.run.id,
            )
            apply_author_affiliations(paper, mapping)
        # OpenAlex 反查兜底（无全文 / LLM 未给机构 / on_compile 模式）：OpenAlex 的
        # authors 已带机构，用 apply_author_affiliations 逐位对齐并汇总 paper.affiliations。
        # DOI 论文发表日期缺失时也要反查一次（走不了上面的 arXiv 回填）。
        need_date = paper.published_at is None and not paper.arxiv_id
        if (not paper.affiliations or need_date) and (paper.arxiv_id or paper.doi):
            try:
                openalex = literature_sources.require_source(
                    "openalex", client=get_openalex_client()
                )
                meta = (
                    await openalex.resolve("arxiv", paper.arxiv_id)
                    if paper.arxiv_id
                    else await openalex.resolve("doi", paper.doi)
                )
                if not paper.affiliations:
                    apply_author_affiliations(paper, (meta or {}).get("authors"))
                if paper.published_at is None:
                    paper.published_at = _parse_iso((meta or {}).get("published"))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 机构补充尽力而为
                logger.warning("affiliation enrich failed for %s", paper.id, exc_info=True)
        # 分段索引（文献问答/idea 生成的知识底座）；失败不影响主流程。
        # 有全文按全文切、没全文建「标题 + 摘要」兜底块；内容池命中的论文可能已有
        # 全文分段（其他方向建的），有则直接复用不重建
        try:
            await ensure_paper_chunks(session, paper)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            failed.append({"id": str(paper.id), "error": f"chunks: {type(e).__name__}: {e}"})
        # 分段写完先提交：后面的抽图是几秒到几十秒的 CPU 活，别让并发的其他论文
        # 一直等这把写锁
        await session.commit()
        # 顺带提取候选图（基础信息 caption=null；筛选注释在 wiki.compile 后做）；
        # 失败不影响全文流程
        if paper.pdf_path and paper.figures is None:
            try:
                candidates = await extract_figures(str(paper.id), Path(paper.pdf_path))
                paper.figures = [c | {"caption": None, "important": False} for c in candidates]
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                failed.append({"id": str(paper.id), "error": f"figures: {type(e).__name__}: {e}"})
        membership.status = "fetched"  # 无全文也进入编译（退化用摘要）
        await session.commit()
        # 常驻文件投影（#719）：PDF 到手即建可辨认别名；幂等（已投影则秒过），
        # best-effort 不进 failed——投影失败不该算这篇论文抽取失败
        file_projection.project_paper_pdf(paper)
        return {"degraded": degraded, "failed": failed}


async def _papers_with_pdf(paper_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not paper_ids:
        return set()
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(Paper.id).where(Paper.id.in_(paper_ids), Paper.pdf_path.is_not(None))
        )
        return set(rows.scalars().all())


@register("wiki.fetch_extract")
async def fetch_extract(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    """只取全文（不写解读）。新建的计划改走 ``wiki.fetch_compile``；保留给计划里还写着
    这一步的存量任务续跑。"""
    knobs = _knobs(ctx)
    top_n = _compile_limit(knobs)
    arxiv = literature_sources.require_source("arxiv", client=get_arxiv_client())

    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        billing_user_id = _ingest_billing_owner(library)
        affil_mode = await get_affiliation_extraction_mode(session)
        # 只处理**本次**打分收下的论文，不去捞历史积压。
        # 以前是扫全库所有 status='scored' 的行，于是「本次通过筛选 1 篇」后面
        # 跟着「下载 12 个 PDF」——两个数字统计的不是同一批论文，看起来像对不上。
        # 代价是被预算截断的运行会把已打分未取全文的论文留在原地，需要另行处理。
        stmt = (
            select(Paper, LibraryPaper)
            .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
            .where(LibraryPaper.library_id == library.id, LibraryPaper.status == "scored")
            .order_by(LibraryPaper.relevance_score.desc().nulls_last())
            .limit(top_n)
        )
        pairs = (await session.execute(stmt.where(_scored_in_this_run(ctx)))).all()
        papers = [p for p, _ in pairs]
        membership_of = {p.id: m for p, m in pairs}
        await _backfill_published_dates(arxiv, papers)
        await session.commit()
        targets = [(p.id, membership_of[p.id].id) for p in papers]
        briefs = [{"id": str(p.id), "title": p.title} for p in papers[:_OBS_LIST_CAP]]
        library_id = library.id

    results = await _gather_bounded(
        _FETCH_CONCURRENCY,
        [
            _fetch_one_paper(
                ctx,
                arxiv,
                pid,
                mid,
                billing_user_id=billing_user_id,
                affil_mode=affil_mode,
                library_id=library_id,
            )
            for pid, mid in targets
        ],
    )
    _reraise_if_cancelled(results)
    fetched = 0
    degraded = 0
    failed: list[dict[str, str]] = []
    for (paper_id, _mid), result in zip(targets, results, strict=True):
        if isinstance(result, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(result).__name__}: {result}"})
            continue
        if result is None:
            continue
        fetched += 1
        degraded += int(result["degraded"])
        failed.extend(result["failed"])

    pdf_ids = await _papers_with_pdf([pid for pid, _ in targets])
    return {
        "processed": len(targets),
        "succeeded": fetched,
        "degraded": degraded,
        "fetched_papers": [{**b, "pdf": uuid.UUID(b["id"]) in pdf_ids} for b in briefs],
        "failed": failed,
    }


# ---- 5. Librarian 图文编译（LLM stage=librarian 多模态，全文优先，中文 wiki 页） ----


async def _compile_one_paper(
    ctx: ActionContext,
    membership_id: uuid.UUID,
    *,
    billing_user_id: uuid.UUID | None,
    guidance: str,
    progress: dict[str, int],
    total: int,
) -> dict[str, Any] | None:
    """单篇编译：独立 session 重新加载 → 挑图注释 → 图文编译 → 自行 commit。

    成功后成员行变成 ``compiled``；不是 ``fetched`` 的（竞态/已处理）返回 None；
    编译失败原样抛出（成员行留在 ``fetched``，之后可补写）。
    """
    project_id = ctx.run.project_id
    async with get_sessionmaker()() as session:
        membership = await session.get(LibraryPaper, membership_id)
        if membership is None or membership.status != "fetched":
            return None  # 竞态/已处理：幂等跳过（正常流不会命中）
        paper = await session.get(Paper, membership.paper_id)
        if paper is None:
            return None
        affil_mode = await get_affiliation_extraction_mode(session)
        progress["n"] += 1
        await ctx.log(f"📖 精读编译 {progress['n']}/{total}：{paper.title}")
        # ① 编译前筛选注释论文图（stage=librarian 多模态）：图文编译要用重要图；
        #    失败仅 log（annotate 内部已带降级），不影响编译。annotate 只改内存对象，
        #    由本任务的 session commit。
        if paper.figures and not figures_annotated(paper.figures):
            try:
                await annotate_figures(
                    paper,
                    paper.figures,
                    llm=ctx.llm,
                    user_id=billing_user_id,
                    project_id=project_id,
                    library_id=membership.library_id,
                    voyage_id=ctx.run.id,
                )
                await session.commit()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("figure annotation failed for paper %s", paper.id, exc_info=True)
        # ② 图文编译（重要图 ≤4 张随 prompt 送入）+ ③ 无效 ![[fig:N]] 标记剥除。
        #    on_compile 模式且尚无机构时顺带带回作者↔机构映射（省一次专门调用）。
        collect_affs = affil_mode == "on_compile" and not paper.affiliations
        compiled = await compile_paper(
            paper,
            session=session,
            llm=ctx.llm,
            user_id=billing_user_id,
            project_id=project_id,
            library_id=membership.library_id,
            voyage_id=ctx.run.id,
            extra_guidance=guidance,
            collect_affiliations=collect_affs,
        )
        # 解读全平台一份：写 paper_wikis（已有则覆盖成本次结果）。编译者记发起
        # 本次同步的人
        await upsert_wiki(
            session,
            paper=paper,
            content=compiled.content,
            evidence=compiled.evidence,
            model=compiled.model or None,
            compiled_by=ctx.run.created_by,
        )
        membership.status = "compiled"
        if compiled.author_affiliations and not paper.affiliations:
            apply_author_affiliations(paper, compiled.author_affiliations)
        await session.commit()
        await ctx.log(
            f"✓ 完成 {progress['n']}/{total}：{paper.title[:50]}（{len(compiled.content)} 字）",
            level="success",
        )
        return {"id": str(paper.id), "title": paper.title}


@register("wiki.compile")
async def compile_wiki(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    """只写解读：补写解读任务（compile_only）用它；也留给计划里还写着这一步的存量任务。"""
    knobs = _knobs(ctx)
    top_n = _compile_limit(knobs)

    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for run: {ctx.run.id}")
        library_id = library.id  # session 关闭后还要用（批尾刷新文件投影）
        billing_user_id = _ingest_billing_owner(library)
        # 幂等断点：已 compiled 的不再进入（status=fetched 才编译）。外层只查 id，每篇
        # 编译在各自独立 session 内重新加载，避免多任务共享一个 AsyncSession。
        stmt = (
            select(LibraryPaper.id, LibraryPaper.paper_id)
            .where(LibraryPaper.library_id == library.id, LibraryPaper.status == "fetched")
            .order_by(LibraryPaper.relevance_score.desc().nulls_last())
        )
        only = _compile_only_ids(ctx)
        if only is not None:
            # 补写解读：就写点名的那几篇（都是之前轮到过、没写成的），不再按 top-N 截
            stmt = stmt.where(LibraryPaper.paper_id.in_(only))
        else:
            # 同 fetch_extract：只编译本次收下的那批，不捞历史积压
            stmt = stmt.where(_scored_in_this_run(ctx)).limit(top_n)
        rows = (await session.execute(stmt)).all()
        membership_ids = [mid for mid, _ in rows]
        paper_ids = [pid for _, pid in rows]

    guidance = ctx.workflow_guidance("wiki.compile")
    total = len(membership_ids)
    progress = {"n": 0}

    def compile_one(membership_id: uuid.UUID) -> Any:
        return _compile_one_paper(
            ctx,
            membership_id,
            billing_user_id=billing_user_id,
            guidance=guidance,
            progress=progress,
            total=total,
        )

    results = await _gather_bounded(_LLM_CONCURRENCY, [compile_one(mid) for mid in membership_ids])
    _reraise_if_cancelled(results)  # worker 被杀须上抛，不当作单篇失败
    # 没写成的在这一批最后再试一次（实测 20 篇里 7 篇因为模型的流被网关中途掐断而
    # 失败，重来一次多半就好）。全军覆没就不试了：那是模型连不上
    retry_at = [i for i, r in enumerate(results) if isinstance(r, Exception)]
    if retry_at and len(retry_at) < len(results):
        progress["n"] -= len(retry_at)
        again = await _gather_bounded(
            _LLM_CONCURRENCY, [compile_one(membership_ids[i]) for i in retry_at]
        )
        _reraise_if_cancelled(again)
        for i, outcome in zip(retry_at, again, strict=True):
            results[i] = outcome

    # gather 后统一汇总（顺序按查询顺序=相关度降序，稳定）
    compiled = 0
    compiled_brief: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    for paper_id, result in zip(paper_ids, results, strict=True):
        if isinstance(result, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(result).__name__}: {result}"})
            await ctx.log(f"✗ 编译失败：{paper_id} — {type(result).__name__}", level="error")
            continue
        if result is None:
            continue
        compiled += 1
        if len(compiled_brief) < _OBS_LIST_CAP:
            compiled_brief.append(result)

    ctx.checkpoint["compiled_count"] = int(ctx.checkpoint.get("compiled_count") or 0) + compiled
    # 没写成解读的论文记在 checkpoint 上（它们的状态仍是 fetched，在论文页点「生成解读」
    # 可以补）：调研进度据此如实显示「N 篇解读没写成」，而不是悄悄少几篇
    ctx.checkpoint["compile_failed"] = [entry["id"] for entry in failed]
    # 常驻文件投影（#719）：本批有新解读才刷新，且整批只重建一次该库 vault——
    # 逐篇重建是 O(N²) 的读写量，批量场景按批收口（best-effort，DB wins）
    if compiled:
        await file_projection.refresh_library_vault_by_id(library_id)
    return {
        "processed": len(paper_ids),
        "succeeded": compiled,
        "compiled_papers": compiled_brief,
        "failed": failed,
    }


# ---- 4+5. 逐篇流水：取全文 → 写解读 → 建索引 ----


async def _index_paper(
    ctx: ActionContext,
    paper_id: uuid.UUID,
    *,
    library_id: uuid.UUID,
    billing_user_id: uuid.UUID | None,
) -> bool:
    """给一篇论文建检索索引：论文级向量 + 摘要兜底块向量 + 全文分段向量。

    返回这篇现在是否整篇可检索。平台还没有向量空间时不做——第一批嵌入定下空间，几篇
    并发去定会撞车——留给 ``wiki.link_concepts`` 整批补；嵌入失败同样留给它补，不算
    这篇论文失败。
    """
    async with get_sessionmaker()() as session:
        space = await active_space(session)
        paper = await session.get(Paper, paper_id)
        if space is None or paper is None:
            return False
        try:
            need_vector = not await papers_with_vector(session, [paper_id], space)
            await session.commit()  # 上面只读：调嵌入接口之前不留事务
            if need_vector:
                vectors, batch_space = await embed_documents(
                    session,
                    [paper_embedding_text(paper)],
                    user_id=billing_user_id,
                    project_id=ctx.run.project_id,
                    library_id=library_id,
                    voyage_id=ctx.run.id,
                )
                await upsert_paper_vector(session, paper_id, vectors[0], batch_space)
            await sync_abstract_chunk_vectors(session, paper_ids=[paper_id])
            await session.commit()
            _embedded, error = await embed_pending_chunks_for_papers(
                session,
                paper_ids=[paper_id],
                llm=ctx.llm,
                user_id=billing_user_id,
                project_id=ctx.run.project_id,
                library_id=library_id,
                voyage_id=ctx.run.id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 索引失败留给 link_concepts 整批补
            await session.rollback()
            logger.warning("indexing paper %s failed", paper_id, exc_info=True)
            return False
        return error is None


@register("wiki.fetch_compile")
async def fetch_compile(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    """取全文、写解读、建索引，每篇论文各走各的。

    以前是两步：全部论文的 PDF 都取完（一篇慢 PDF 能卡满 120 秒）才开始写第一篇解读。
    现在每篇取到全文（或超时退化成摘要）就去排队写解读，写完就建索引；下载和写解读
    各有各的并发上限（模型请求同时在途的数再由 provider 那道自适应的闸管，见
    core/llm/concurrency.py），快的论文不等慢的。

    断点续跑按成员行状态：``scored`` 从取全文开始，``fetched`` 直接写解读，
    ``compiled`` 只补索引。一批的范围按本次打分收下、相关度最高的 top-N 定（含已做完的），
    所以重跑既不重做、也不会因为做完的那几篇让出名额而多捞论文。
    """
    knobs = _knobs(ctx)
    top_n = _compile_limit(knobs)
    arxiv = literature_sources.require_source("arxiv", client=get_arxiv_client())

    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for run: {ctx.run.id}")
        library_id = library.id
        billing_user_id = _ingest_billing_owner(library)
        affil_mode = await get_affiliation_extraction_mode(session)
        stmt = (
            select(Paper, LibraryPaper)
            .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
            .where(
                LibraryPaper.library_id == library.id,
                LibraryPaper.status.in_(PAPER_STATUS_GROUPS["library"]),
                _scored_in_this_run(ctx),
            )
            .order_by(LibraryPaper.relevance_score.desc().nulls_last(), Paper.id)
            .limit(top_n)
        )
        pairs = (await session.execute(stmt)).all()
        await _backfill_published_dates(
            arxiv, [p for p, m in pairs if m.status in PAPER_STATUS_GROUPS["pending_compile"]]
        )
        await session.commit()
        targets = [(p.id, m.id, m.status) for p, m in pairs]
        briefs = [{"id": str(p.id), "title": p.title} for p, _m in pairs[:_OBS_LIST_CAP]]
        title_of = {p.id: p.title for p, _m in pairs}

    guidance = ctx.workflow_guidance("wiki.compile")
    fetch_slots = asyncio.Semaphore(_FETCH_CONCURRENCY)
    model_slots = asyncio.Semaphore(_LLM_CONCURRENCY)
    progress = {"n": 0}
    total = sum(1 for *_ids, status in targets if status in PAPER_STATUS_GROUPS["pending_compile"])

    async def summarise(membership_id: uuid.UUID) -> dict[str, Any] | BaseException | None:
        async with model_slots:
            try:
                return await _compile_one_paper(
                    ctx,
                    membership_id,
                    billing_user_id=billing_user_id,
                    guidance=guidance,
                    progress=progress,
                    total=total,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 单篇没写成：记下，批尾再试一次
                return e

    async def index(paper_id: uuid.UUID) -> bool:
        return await _index_paper(
            ctx, paper_id, library_id=library_id, billing_user_id=billing_user_id
        )

    async def flow(paper_id: uuid.UUID, membership_id: uuid.UUID, status: str) -> dict[str, Any]:
        out: dict[str, Any] = {"fetch": None, "summary": None, "indexed": False}
        if status == "scored":
            async with fetch_slots:
                try:
                    out["fetch"] = await _fetch_one_paper(
                        ctx,
                        arxiv,
                        paper_id,
                        membership_id,
                        billing_user_id=billing_user_id,
                        affil_mode=affil_mode,
                        library_id=library_id,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — 取全文这一段整个出错：这篇不往下走
                    out["fetch"] = e
                    return out
        if status in PAPER_STATUS_GROUPS["pending_compile"]:
            out["summary"] = await summarise(membership_id)
            if not isinstance(out["summary"], dict):
                return out
        out["indexed"] = await index(paper_id)
        return out

    results = await asyncio.gather(
        *(flow(pid, mid, status) for pid, mid, status in targets), return_exceptions=True
    )
    _reraise_if_cancelled(results)
    # 没写成的解读在这一批最后再试一次（流被网关中途掐断，重来一次多半就好）。全军
    # 覆没就不试了：那是模型连不上
    attempted = [
        i for i, r in enumerate(results) if isinstance(r, dict) and r["summary"] is not None
    ]
    retry_at = [i for i in attempted if isinstance(results[i]["summary"], Exception)]
    if retry_at and len(retry_at) < len(attempted):
        progress["n"] -= len(retry_at)

        async def again(i: int) -> None:
            paper_id, membership_id, _status = targets[i]
            outcome = await summarise(membership_id)
            results[i]["summary"] = outcome
            results[i]["indexed"] = isinstance(outcome, dict) and await index(paper_id)

        await asyncio.gather(*(again(i) for i in retry_at))

    newly_fetched = degraded = compiled_now = indexed = 0
    fetched_total = 0
    compiled_brief: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    compile_failed: list[str] = []
    for (paper_id, _mid, status), result in zip(targets, results, strict=True):
        if isinstance(result, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(result).__name__}: {result}"})
            continue
        fetch, summary = result["fetch"], result["summary"]
        if isinstance(fetch, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(fetch).__name__}: {fetch}"})
            continue
        if isinstance(fetch, dict):
            newly_fetched += 1
            degraded += int(fetch["degraded"])
            failed.extend(fetch["failed"])
        fetched_total += 1
        if isinstance(summary, BaseException):
            failed.append({"id": str(paper_id), "error": f"{type(summary).__name__}: {summary}"})
            compile_failed.append(str(paper_id))
            await ctx.log(f"✗ 编译失败：{paper_id} — {type(summary).__name__}", level="error")
            continue
        if isinstance(summary, dict):
            compiled_now += 1
        done = summary is not None or status not in PAPER_STATUS_GROUPS["pending_compile"]
        if done and len(compiled_brief) < _OBS_LIST_CAP:
            compiled_brief.append(
                summary
                if isinstance(summary, dict)
                else {"id": str(paper_id), "title": title_of[paper_id]}
            )
        indexed += int(result["indexed"])
    summarised = sum(
        1
        for (_pid, _mid, status), result in zip(targets, results, strict=True)
        if isinstance(result, dict)
        and (
            isinstance(result["summary"], dict)
            or (result["summary"] is None and status in PAPER_STATUS_GROUPS["compiled_any"])
        )
    )

    # 这一步管这一批的全部解读：重跑时之前已写好的也算在内（断点前那次的计数随崩溃丢了）
    ctx.checkpoint["compiled_count"] = summarised
    ctx.checkpoint["compile_failed"] = compile_failed
    if compiled_now:
        await file_projection.refresh_library_vault_by_id(library_id)
    pdf_ids = await _papers_with_pdf([pid for pid, *_ in targets])
    return {
        "processed": len(targets),
        # 取全文：过了这一段的篇数（含之前做完的）与这次新取的篇数
        "fetched": fetched_total,
        "newly_fetched": newly_fetched,
        "degraded": degraded,
        "fetched_papers": [{**b, "pdf": uuid.UUID(b["id"]) in pdf_ids} for b in briefs],
        # 写解读：这一批写好的篇数（含之前写好的）
        "succeeded": summarised,
        "compiled_papers": compiled_brief,
        "summarise_failed": len(compile_failed),
        # 建索引：这次建好、整篇可检索的篇数；没建上的由 wiki.link_concepts 整批补
        "indexed": indexed,
        "failed": failed,
    }


# ---- 6. 概念上链 + embedding ----

_EMBED_BATCH = 64


async def _index_kept_abstracts(
    session: AsyncSession,
    *,
    library_id: uuid.UUID,
    user_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
    voyage_id: uuid.UUID | None,
) -> tuple[int, str | None]:
    """给库内还没有任何可检索分段的论文建「标题 + 摘要」索引，返回 (建了几篇, 错误)。

    每篇一个摘要块 + 一条论文级向量（块的向量是它的拷贝）。分批做，每批先调嵌入、
    再写库并提交——不带着写事务等嵌入接口。嵌入失败只报在结果里，不让这一步失败。
    """
    space = await active_space(session)
    papers = list(
        (
            await session.execute(
                select(Paper)
                .join(LibraryPaper, LibraryPaper.paper_id == Paper.id)
                .where(
                    LibraryPaper.library_id == library_id,
                    LibraryPaper.status.in_(PAPER_STATUS_GROUPS["library"]),
                )
                .order_by(LibraryPaper.relevance_score.desc().nulls_last(), Paper.id)
            )
        )
        .scalars()
        .all()
    )
    if not papers:
        return 0, None
    chunk_rows = (
        await session.execute(
            select(PaperChunk.id, PaperChunk.paper_id).where(
                PaperChunk.paper_id.in_([p.id for p in papers])
            )
        )
    ).all()
    with_vector = (
        await chunks_with_vector(session, [cid for cid, _ in chunk_rows], space)
        if space is not None and chunk_rows
        else set()
    )
    searchable = {pid for cid, pid in chunk_rows if cid in with_vector}
    has_chunk = {pid for _cid, pid in chunk_rows}
    todo = [p for p in papers if p.id not in searchable and (p.title or p.abstract)]
    if not todo:
        return 0, None
    indexed = 0
    for start in range(0, len(todo), _EMBED_BATCH):
        batch = todo[start : start + _EMBED_BATCH]
        have = await papers_with_vector(session, [p.id for p in batch], space) if space else set()
        need = [p for p in batch if p.id not in have]
        await session.commit()  # 上面只读：调嵌入接口之前不留事务
        try:
            if need:
                vectors, batch_space = await embed_documents(
                    session,
                    [paper_embedding_text(p) for p in need],
                    user_id=user_id,
                    project_id=project_id,
                    library_id=library_id,
                    voyage_id=voyage_id,
                )
                for paper, vector in zip(need, vectors, strict=True):
                    await upsert_paper_vector(session, paper.id, vector, batch_space)
            for paper in batch:
                if paper.id not in has_chunk:
                    await ensure_paper_chunks(session, paper)
            await sync_abstract_chunk_vectors(session, paper_ids=[p.id for p in batch])
            await session.commit()
            indexed += len(batch)
            space = space or await active_space(session)
        except asyncio.CancelledError:
            raise
        except NotImplementedError:
            await session.rollback()
            return indexed, "provider does not support embeddings"
        except Exception as e:  # noqa: BLE001 — 索引失败不影响这一步的其余结果
            await session.rollback()
            return indexed, f"{type(e).__name__}: {e}"
    return indexed, None


@register("wiki.link_concepts")
async def link_concepts(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for run: {ctx.run.id}")
        billing_user_id = _ingest_billing_owner(library)
        # 全库上链逻辑与手动补建端点共用（services/concepts.py）
        stats, papers = await link_all_paper_concepts(
            session,
            library_id=library.id,
            llm=ctx.llm,
            user_id=billing_user_id,
            project_id=ctx.run.project_id,
            voyage_id=ctx.run.id,
        )
        created = int(stats["concepts_created"])
        promoted_names = list(stats["promoted_concepts"])
        new_links = int(stats["links_created"])

        # embedding：编译完成且在激活空间下尚无向量的论文批量嵌入（不支持则跳过）
        embedded = 0
        embed_error: str | None = None
        space = await active_space(session)
        done = (
            await papers_with_vector(session, [p.id for p in papers], space)
            if space is not None
            else set()
        )
        pending = [p for p in papers if p.id not in done]
        if pending:
            # 文本口径与手动补全/每日池共用（services/paper_enrich.paper_embedding_text）
            texts = [paper_embedding_text(p) for p in pending]
            try:
                vectors, batch_space = await embed_documents(
                    session,
                    texts,
                    user_id=billing_user_id,
                    project_id=ctx.run.project_id,
                    library_id=library.id,
                    voyage_id=ctx.run.id,
                )
                for paper, vector in zip(pending, vectors, strict=True):
                    await upsert_paper_vector(session, paper.id, vector, batch_space)
                    embedded += 1
                await session.commit()
            except asyncio.CancelledError:
                raise
            except NotImplementedError:
                embed_error = "provider does not support embeddings"
            except Exception as e:  # noqa: BLE001 — 嵌入失败不影响上链结果
                embed_error = f"{type(e).__name__}: {e}"

        # 摘要兜底块的向量 = 论文级向量的拷贝（零 token，不受任何开关控制），排在嵌入之后
        await sync_abstract_chunk_vectors(session, paper_ids=[p.id for p in papers])
        await session.commit()

        # 留在库里、但这次没轮到写解读的论文（超出 compile_top_n 的那些）：至少让它们
        # 按摘要能被检索到。以前只有写了解读的那几十篇有索引——留下 60 篇，寻找假设时
        # 能引用的只有 10–20 篇
        abstract_indexed, abstract_index_error = await _index_kept_abstracts(
            session,
            library_id=library.id,
            user_id=billing_user_id,
            project_id=ctx.run.project_id,
            voyage_id=ctx.run.id,
        )

        # 分段向量：补齐缺失的 chunk embedding（文献问答检索底座）。
        # 最大化模式放开单次 2000 段的默认上限（否则大批量编译后向量长期欠账）
        embed_kwargs: dict[str, Any] = (
            {"limit": _UNLIMITED_CHUNK_SENTINEL} if _unlimited(_knobs(ctx)) else {}
        )
        chunks_embedded, chunk_embed_error = await embed_pending_chunks(
            session,
            library_id=library.id,
            llm=ctx.llm,
            user_id=billing_user_id,
            project_id=ctx.run.project_id,
            voyage_id=ctx.run.id,
            **embed_kwargs,
        )

    return {
        "papers": len(papers),
        "concepts_created": created,
        "links_created": new_links,
        "links_removed": int(stats["links_removed"]),
        "concepts_removed": int(stats["concepts_removed"]),
        # 新词条先记候选（不可见、不生成定义），被 ≥2 篇论文用到才复核转正进概念库；
        # 面向用户的「新增概念」报的是转正数，不是 concepts_created
        "concepts_promoted": int(stats["concepts_promoted"]),
        "new_concepts": promoted_names[:_OBS_LIST_CAP],
        # 复核时被判定「根本不是概念」而下架的（fig:1、编号、半句话……）
        "concepts_rejected": int(stats["concepts_rejected"]),
        "embedded": embedded,
        "embed_error": embed_error,
        "chunks_embedded": chunks_embedded,
        "chunk_embed_error": chunk_embed_error,
        # 没写解读、只按摘要建了索引的论文数
        "abstract_indexed": abstract_indexed,
        "abstract_index_error": abstract_index_error,
    }


# ---- 7. 每日简报（持久化；失败会阻止后续水位线提交） ----


@register("wiki.daily_digest")
async def daily_digest(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for run: {ctx.run.id}")
        digest = await create_daily_digest(
            session,
            run=ctx.run,
            library=library,
            checkpoint=ctx.checkpoint,
            llm=ctx.llm,
            user_id=_ingest_billing_owner(library),
            extra_guidance=ctx.workflow_guidance("wiki.daily_digest"),
        )
    ctx.checkpoint["daily_digest_id"] = str(digest.id)
    await ctx.log(f"每日简报已生成：{digest.report_date.isoformat()}", level="success")
    return {
        "digest_id": str(digest.id),
        "report_date": digest.report_date.isoformat(),
        "kept": int(digest.counts.get("kept") or 0),
        "excluded": int(digest.counts.get("excluded") or 0),
        "signals": len(digest.cross_paper_signals),
    }


# ---- 8. 滚动趋势综合（持久化快照） ----


@register("wiki.trend_synthesize")
async def trend_synthesize(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        if library is None:
            raise ValueError(f"library not found for run: {ctx.run.id}")
        digest = await synthesize_rolling_trends(
            session,
            run=ctx.run,
            library=library,
            llm=ctx.llm,
            user_id=_ingest_billing_owner(library),
            extra_guidance=ctx.workflow_guidance("wiki.trend_synthesize"),
        )
    ctx.checkpoint["trend_digest_id"] = str(digest.id)
    await ctx.log(f"滚动趋势已更新：{len(digest.rolling_trends)} 条主线", level="success")
    return {
        "digest_id": str(digest.id),
        "trends": len(digest.rolling_trends),
        "model": digest.trend_model,
    }


# ---- 9. 更新水位线 + 活动流 ----


@register("wiki.update_watermark")
async def update_watermark(ctx: ActionContext, params: dict[str, Any]) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        library = await _resolve_library(session, ctx)
        # 水位线权威源在库（P8a）：写 library.ingest_state；起源课题 project.ingest_state
        # 不再是权威（overview「上次同步时间」读库）。
        state = dict((library.ingest_state if library else None) or {})
        previous = state.get("watermark")

        # 预算耗尽时引擎会把剩余步骤置 obsolete，再拿最后一个待办步骤当隐式收尾——
        # 而本流水线的最后一步正是这里。那种情况下推进水位线等于「一篇没处理，却宣布
        # 这段时间已经看过了」，下次同步会直接跳过这批论文。所以截断时保持原水位线。
        truncated = (
            await session.scalar(
                select(func.count())
                .select_from(VoyageStep)
                .where(VoyageStep.run_id == ctx.run.id, VoyageStep.status == "obsolete")
            )
        ) or 0
        # 任务声明了不生成简报和趋势（params.skip_digest，「研究」的文献检索）时不查这一条
        if not truncated and _params(ctx).get("skip_digest") is not True:
            digest = (
                await session.execute(
                    select(LibraryResearchDigest).where(
                        LibraryResearchDigest.voyage_id == ctx.run.id,
                        LibraryResearchDigest.trend_model.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if digest is None:
                raise ValueError(
                    "daily digest/trend snapshot missing; refusing to advance watermark"
                )
        watermark = (
            previous if truncated else (ctx.checkpoint.get("watermark_candidate") or previous)
        )
        finished_at = utcnow().isoformat()
        state["watermark"] = watermark
        state["last_run"] = {"voyage_id": str(ctx.run.id), "finished_at": finished_at}
        if library is not None:
            library.ingest_state = state

        compiled_count = int(ctx.checkpoint.get("compiled_count") or 0)
        message = (
            f"文献调研被预算截断：本次编译 {compiled_count} 篇；进度未记录，下次会重新处理"
            if truncated
            else f"文献调研完成：本次编译 {compiled_count} 篇 wiki 页"
        )
        session.add(
            Activity(
                project_id=ctx.run.project_id,
                library_id=library.id if library is not None else None,
                actor="agent:librarian",
                kind="ingest.completed",
                message=message,
                payload={
                    "voyage_id": str(ctx.run.id),
                    "mode": _mode(ctx),
                    "compiled": compiled_count,
                    "watermark": watermark,
                    "truncated": bool(truncated),
                },
            )
        )
        await session.commit()

    return {
        "watermark": watermark,
        "compiled": int(ctx.checkpoint.get("compiled_count") or 0),
        "truncated": bool(truncated),
    }
