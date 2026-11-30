"""手动添加文献：arxiv_id / doi / bibtex 三选一（docs/task-system.md §7，不 import fastapi）。"""

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.texts import render, say
from app.models.paper import Paper, new_paper
from app.services.dedup import dedup_key_for, pool_dedup_key
from app.services.libraries import (
    ensure_membership,
    find_pool_paper,
    get_library_for_project,
    get_membership,
)
from app.services.literature import get_arxiv_client, get_openalex_client, get_s2_client
from app.services.literature import sources as literature_sources
from app.services.literature.arxiv import ArxivRateLimitedError, normalize_arxiv_id

logger = logging.getLogger(__name__)

_BRACES_RE = re.compile(r"[{}]")
_WS_RE = re.compile(r"\s+")

#: 各源的客户端注入缝：模块属性 get_*_client 是既有测试/调试面（monkeypatch
#: 这里的名字即可换掉客户端），适配器形状则由源注册表决定。lambda 里按名字
#: 现取，保证 monkeypatch 对后续调用生效。
_CLIENT_SEAMS: dict[str, Any] = {
    "arxiv": lambda: get_arxiv_client(),
    "openalex": lambda: get_openalex_client(),
    "semantic": lambda: get_s2_client(),
}


def _source(source_id: str) -> Any:
    """经注册表取源适配器（客户端沿用本模块的注入缝）。"""
    seam = _CLIENT_SEAMS.get(source_id)
    return literature_sources.require_source(source_id, client=seam() if seam is not None else None)


class ParseFailedError(Exception):
    """来源解析失败（arxiv/DOI 查不到、bibtex 不合法等），str(e) 为原因（中文原句）。

    用 :meth:`coded` 抛的带一份 ``i18n``（``core/texts.py`` 的 ``import.*`` code + 参数），
    界面按请求语言渲染（:meth:`localized`）；``str(e)`` 仍是原来那句中文，老调用方不变。
    """

    def __init__(self, message: str, *, i18n: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.i18n = i18n

    @classmethod
    def coded(cls, code: str, **params: Any) -> "ParseFailedError":
        text, i18n = say(f"import.{code}", **params)
        return cls(text, i18n=i18n)

    @property
    def code(self) -> str | None:
        return self.i18n["code"] if self.i18n else None

    def localized(self, lang: str | None = None) -> str:
        """按语言（缺省：当前请求的语言）渲染的原因；没有 code 的老写法原样返回。"""
        return (render(self.i18n, lang=lang) if self.i18n else None) or str(self)


class DuplicatePaperError(Exception):
    """本方向库内已有同一篇论文（内容池命中且成员行已存在）。"""

    def __init__(self, paper_id: uuid.UUID) -> None:
        super().__init__(str(paper_id))
        self.paper_id = paper_id


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = _WS_RE.sub(" ", _BRACES_RE.sub("", value)).strip()
    return cleaned or None


def parse_bibtex_entry(bibtex: str) -> dict[str, Any]:
    """解析单条 bibtex 条目 → Paper 字段（title 必需；author/year/venue/doi/url 尽量取）。"""
    import bibtexparser
    from bibtexparser.bparser import BibTexParser

    try:
        parser = BibTexParser(common_strings=True)
        parser.ignore_nonstandard_types = False
        db = bibtexparser.loads(bibtex, parser=parser)
    except Exception as e:  # noqa: BLE001 — bibtexparser 解析异常统一归为解析失败
        raise ParseFailedError.coded("bibtex_unreadable", error=type(e).__name__) from e
    if not db.entries:
        raise ParseFailedError.coded("bibtex_empty")
    entry = db.entries[0]
    title = _clean(entry.get("title"))
    if not title:
        raise ParseFailedError.coded("bibtex_no_title")
    authors = [
        {"name": name}
        for raw in (entry.get("author") or "").split(" and ")
        if (name := _clean(raw))
    ]
    year: int | None = None
    year_match = re.search(r"\d{4}", entry.get("year") or "")
    if year_match:
        year = int(year_match.group())
    venue = _clean(entry.get("journal") or entry.get("booktitle"))
    arxiv_id = None
    if entry.get("eprint") and "arxiv" in (entry.get("archiveprefix") or "arxiv").lower():
        arxiv_id = normalize_arxiv_id(entry["eprint"])
    return {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "doi": _clean(entry.get("doi")),
        "url": _clean(entry.get("url")),
        "arxiv_id": arxiv_id,
        "abstract": _clean(entry.get("abstract")),
    }


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # OpenAlex 的 publication_date 是纯日期，parse 出来无时区 → 按 UTC 处理
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def _fields_from_openalex_arxiv(arxiv_id: str) -> dict[str, Any]:
    """arXiv 限流时的兜底：同一篇论文 OpenAlex 也有元数据。

    字段会少一点（摘要常缺、分类没有），但**能加进来的半篇远胜于加不进来**——
    用户手里就是那个编号，让他因为上游限流而干等着，等于我们把别人的故障转嫁给他。
    """
    normalized = normalize_arxiv_id(arxiv_id)
    meta = await _source("openalex").resolve("arxiv", normalized)
    if meta is None or not meta.get("title"):
        raise ParseFailedError.coded("arxiv_limited_not_found", id=normalized)
    return {
        "title": meta["title"],
        "authors": meta.get("authors"),
        "affiliations": meta.get("affiliations") or [],
        "abstract": meta.get("abstract"),
        "year": meta.get("year"),
        "venue": meta.get("venue"),
        "doi": meta.get("doi"),
        "url": meta.get("url") or f"https://arxiv.org/abs/{normalized}",
        "arxiv_id": normalized,
        "published_at": _parse_iso(meta.get("published")),
    }


def _fields_from_arxiv_entry(entry: dict[str, Any], fallback_id: str) -> dict[str, Any]:
    """把 arXiv 客户端条目转成统一字段；单篇与批量解析共用。"""
    return {
        "title": entry["title"],
        "authors": entry.get("authors"),
        "abstract": entry.get("abstract"),
        "year": entry.get("year"),
        "venue": entry.get("primary_category"),
        "doi": entry.get("doi"),
        "url": entry.get("url"),
        "arxiv_id": entry.get("arxiv_id") or fallback_id,
        "published_at": _parse_iso(entry.get("published")),
    }


async def _fields_from_arxiv_source(arxiv_id: str) -> dict[str, Any]:
    """arXiv 本尊解析一个编号（级联首选；限流上抛给级联循环兜底）。"""
    entry = await _source("arxiv").resolve("arxiv", arxiv_id)
    if entry is None:
        raise ParseFailedError.coded("arxiv_not_found", id=arxiv_id)
    return _fields_from_arxiv_entry(entry, arxiv_id)


#: 按 (源 id, 标识类型) 索引的字段构造器。级联**顺序**不写在这里——由注册表的
#: resolve 元数据（sources.resolvers_for）给出：arXiv 号先问 arXiv，限流才轮到
#: OpenAlex。字段映射按源各有一套（半篇元数据的取舍不同），所以留在本模块。
_FIELD_BUILDERS: dict[tuple[str, str], Any] = {
    ("arxiv", "arxiv"): lambda value: _fields_from_arxiv_source(value),
    ("openalex", "arxiv"): lambda value: _fields_from_openalex_arxiv(value),
}


async def _fields_from_arxiv(arxiv_id: str) -> dict[str, Any]:
    normalized = normalize_arxiv_id(arxiv_id)
    chain = [
        source_id
        for source_id in literature_sources.resolvers_for("arxiv")
        if (source_id, "arxiv") in _FIELD_BUILDERS
    ]
    for index, source_id in enumerate(chain):
        try:
            return await _FIELD_BUILDERS[(source_id, "arxiv")](normalized)
        except ArxivRateLimitedError:
            # arXiv 限流是常态（尤其每日抓取跑完之后）。这条路以前直接抛到端点、变成
            # 一句「Internal Server Error」——用户既不知道发生了什么，也不知道要不要重试。
            # 只有「可重试」的失败才继续级联；「查不到」是终局答案，不换源重问。
            if index + 1 >= len(chain):
                raise
            logger.warning("arxiv rate-limited, falling back to OpenAlex for %s", normalized)
    raise ParseFailedError.coded("arxiv_not_found", id=normalized)  # chain 为空的防御位


#: 批量解析里「逐项兜底」的墙钟预算。接口是同步的，超了就把剩下的记成查不到，
#: 让调用方拿到一份大部分可用的结果，而不是等到网关掐断、什么都没有。
_BATCH_FALLBACK_BUDGET_SECONDS = 20.0


async def resolve_arxiv_fields_batch(arxiv_ids: list[str]) -> list[dict[str, Any]]:
    """一次请求批量解析 arXiv 元数据，结果与输入顺序一一对应。

    arXiv 支持 ``id_list``，因此 50 个锚点只占一次受限请求。缺失条目再逐项用
    OpenAlex 兜底；某一项失败只在该项返回 ``error``，不拖垮整批。
    """
    normalized = [normalize_arxiv_id(value) for value in arxiv_ids]
    unique_ids = list(dict.fromkeys(normalized))
    rate_limited = False
    try:
        entries = await _source("arxiv").fetch_by_ids(unique_ids)
    except ArxivRateLimitedError:
        logger.warning("arxiv rate-limited while resolving %d anchors", len(unique_ids))
        entries = []
        rate_limited = True

    fields_by_id = {
        normalize_arxiv_id(str(entry.get("arxiv_id") or "")): _fields_from_arxiv_entry(
            entry, normalize_arxiv_id(str(entry.get("arxiv_id") or ""))
        )
        for entry in entries
        if entry.get("arxiv_id") and entry.get("title")
    }
    errors_by_id: dict[str, str] = {}
    missing = [arxiv_id for arxiv_id in unique_ids if arxiv_id not in fields_by_id]

    # 兜底整体设一个墙钟预算。这个接口是同步 POST，前端开着解析中的对话框等它；
    # 而缺失项是逐个打 OpenAlex 的，arXiv 一限流就变成「50 个 id 串行请求」——
    # 最坏情况远超网关超时，用户看到的是转圈转到断线，一条元数据也没拿到。
    # 超预算的部分不再去查，按「查不到」返回：拿到 45 条加 5 条错误，
    # 比整个请求超时有用得多。
    deadline = asyncio.get_running_loop().time() + _BATCH_FALLBACK_BUDGET_SECONDS
    for arxiv_id in missing:
        if asyncio.get_running_loop().time() >= deadline:
            errors_by_id[arxiv_id] = f"解析超时，未能确认 {arxiv_id}（可稍后重试）"
            continue
        try:
            fields_by_id[arxiv_id] = await _fields_from_openalex_arxiv(arxiv_id)
        except ParseFailedError:
            errors_by_id[arxiv_id] = (
                f"arXiv 正在限流，OpenAlex 上也查不到 {arxiv_id}"
                if rate_limited
                else f"arxiv 上查不到编号 {arxiv_id}"
            )
        except Exception as e:  # noqa: BLE001 — 单个兜底源失败不影响其它锚点
            logger.warning("anchor metadata fallback failed for %s", arxiv_id, exc_info=True)
            errors_by_id[arxiv_id] = f"{type(e).__name__}: {e}"

    results: list[dict[str, Any]] = []
    for arxiv_id in normalized:
        fields = fields_by_id.get(arxiv_id)
        if fields is None:
            results.append({"arxiv_id": arxiv_id, "error": errors_by_id[arxiv_id]})
        else:
            results.append(fields)
    return results


async def resolve_refs_batch(refs: list[str]) -> list[dict[str, Any]]:
    """批量解析任意标识（arXiv / DOI / PMID），结果与输入顺序一一对应（#821）。

    arXiv 编号仍走一次批量请求；DOI、PMID 逐项经 OpenAlex，共用同一个墙钟预算。
    每项结果带 ``kind`` 与规范值；认不出或查不到的只在该项返回 ``error``。
    """
    from app.services.paper_identifiers import parse_paper_ref

    parsed = [parse_paper_ref(raw) for raw in refs]
    arxiv_values = [ref.value for ref in parsed if ref is not None and ref.kind == "arxiv"]
    arxiv_results = (
        iter(await resolve_arxiv_fields_batch(arxiv_values)) if arxiv_values else iter(())
    )
    deadline = asyncio.get_running_loop().time() + _BATCH_FALLBACK_BUDGET_SECONDS
    out: list[dict[str, Any]] = []
    for raw, ref in zip(refs, parsed, strict=True):
        if ref is None:
            out.append({"kind": None, "error": f"不是可识别的 arXiv 编号、DOI 或 PMID：{raw}"})
            continue
        if ref.kind == "arxiv":
            out.append({"kind": "arxiv", **next(arxiv_results)})
            continue
        base = {"kind": ref.kind, ref.kind: ref.value}
        if asyncio.get_running_loop().time() >= deadline:
            out.append({**base, "error": f"解析超时，未能确认 {ref.value}（可稍后重试）"})
            continue
        try:
            fields = (
                await _fields_from_doi(ref.value)
                if ref.kind == "doi"
                else await _fields_from_pmid(ref.value)
            )
            out.append({**base, **fields, ref.kind: ref.value})
        except ParseFailedError as e:
            out.append({**base, "error": str(e)})
        except Exception as e:  # noqa: BLE001 — 单项失败不影响其它锚点
            logger.warning("anchor metadata lookup failed for %s", ref.value, exc_info=True)
            out.append({**base, "error": f"{type(e).__name__}: {e}"})
    return out


async def _fields_from_doi(doi: str) -> dict[str, Any]:
    doi = doi.strip().removeprefix("https://doi.org/")
    # DOI 目前只有 OpenAlex 能解析（resolvers_for("doi")）；注册新源后自动排进级联
    meta = await _source("openalex").resolve("doi", doi)
    if meta is None or not meta.get("title"):
        raise ParseFailedError.coded("doi_not_found", doi=doi)
    return {
        "title": meta["title"],
        "authors": meta.get("authors"),
        "affiliations": meta.get("affiliations") or [],
        "year": meta.get("year"),
        "venue": meta.get("venue"),
        "doi": meta.get("doi") or doi,
        "url": meta.get("url") or f"https://doi.org/{doi}",
        "published_at": _parse_iso(meta.get("published")),
    }


async def _fields_from_pmid(pmid: str) -> dict[str, Any]:
    """按 PubMed 编号解析（经 OpenAlex，#821）。以前 PMID 没有入口，粘进来会被当成 arXiv 编号。"""
    from app.services.paper_identifiers import normalize_pmid

    try:
        normalized = normalize_pmid(pmid)
    except ValueError as e:
        raise ParseFailedError.coded("pmid_invalid", value=repr(pmid)) from e
    try:
        meta = await _source("openalex").resolve("pmid", normalized)
    except Exception as e:  # noqa: BLE001 - upstream failures become a readable import error
        raise ParseFailedError.coded(
            "pmid_lookup_failed", pmid=normalized, error=type(e).__name__
        ) from e
    if meta is None or not meta.get("title"):
        raise ParseFailedError.coded("pmid_not_found", pmid=normalized)
    doi = meta.get("doi")
    return {
        "title": meta["title"],
        "authors": meta.get("authors"),
        "affiliations": meta.get("affiliations") or [],
        "abstract": meta.get("abstract"),
        "year": meta.get("year"),
        "venue": meta.get("venue"),
        "doi": doi,
        "url": meta.get("url") or f"https://pubmed.ncbi.nlm.nih.gov/{normalized}/",
        "published_at": _parse_iso(meta.get("published")),
        "external_ids": {k: v for k, v in (("pmid", normalized), ("doi", doi)) if v},
    }


def normalize_corpus_id(raw: str) -> str:
    """Accept a numeric Semantic Scholar Corpus ID or its ``CorpusId:`` form."""
    value = raw.strip()
    if value.lower().startswith("corpusid:"):
        value = value.split(":", 1)[1].strip()
    if not value.isdigit() or int(value) <= 0:
        raise ParseFailedError.coded("corpus_id_invalid")
    return str(int(value))


async def _fields_from_corpus_id(corpus_id: str) -> dict[str, Any]:
    normalized = normalize_corpus_id(corpus_id)
    try:
        meta = await _source("semantic").resolve("corpus_id", normalized)
    except Exception as e:  # noqa: BLE001 - upstream failures become a readable import error
        raise ParseFailedError.coded(
            "corpus_id_lookup_failed", corpus_id=normalized, error=type(e).__name__
        ) from e
    title = _clean(meta.get("title"))
    if not title:
        raise ParseFailedError.coded("corpus_id_not_found", corpus_id=normalized)
    external = meta.get("externalIds") or {}
    arxiv_id = normalize_arxiv_id(str(external["ArXiv"])) if external.get("ArXiv") else None
    doi = _clean(str(external["DOI"])) if external.get("DOI") else None
    authors = [
        {"name": str(author["name"]).strip()}
        for author in (meta.get("authors") or [])
        if isinstance(author, dict) and str(author.get("name") or "").strip()
    ]
    return {
        "title": title,
        "authors": authors or None,
        "abstract": _clean(meta.get("abstract")),
        "year": meta.get("year"),
        "venue": _clean(meta.get("venue")),
        "doi": doi,
        "url": _clean(meta.get("url")),
        "arxiv_id": arxiv_id,
        "published_at": _parse_iso(meta.get("publicationDate")),
        "external_ids": {
            key: value
            for key, value in (
                ("s2", meta.get("paperId")),
                ("corpus_id", normalized),
                ("arxiv", arxiv_id),
                ("doi", doi),
            )
            if value
        },
    }


async def resolve_fields(
    *,
    arxiv_id: str | None = None,
    doi: str | None = None,
    corpus_id: str | None = None,
    bibtex: str | None = None,
    pmid: str | None = None,
) -> dict[str, Any]:
    """按来源解析论文字段（arxiv > doi > pmid > corpus_id > bibtex）；失败抛 ParseFailedError。"""
    if arxiv_id:
        return await _fields_from_arxiv(arxiv_id)
    if doi:
        return await _fields_from_doi(doi)
    if pmid:
        return await _fields_from_pmid(pmid)
    if corpus_id:
        return await _fields_from_corpus_id(corpus_id)
    return parse_bibtex_entry(bibtex or "")


async def create_pool_paper_stub(
    session: AsyncSession,
    *,
    fields: dict[str, Any],
) -> Paper:
    """按解析字段建内容池 Paper（source=manual）——只落元数据，**不下载 PDF、不抽全文**。

    重活（下载/抽取/向量化/打分）交给后台任务 enrich_paper 分阶段做；此处只做同步、
    确定性的建行工作。调用方负责先查池去重（find_pool_paper）与收尾 commit。
    """
    external_ids: dict[str, str] = dict(fields.get("external_ids") or {})
    if fields.get("arxiv_id"):
        external_ids["arxiv"] = fields["arxiv_id"]
    if fields.get("doi"):
        external_ids["doi"] = fields["doi"]
    paper = new_paper(
        source="manual",
        dedup_key=pool_dedup_key(
            arxiv_id=fields.get("arxiv_id"),
            doi=fields.get("doi"),
            title=fields["title"],
            year=fields.get("year"),
            authors=fields.get("authors"),
        ),
        arxiv_id=fields.get("arxiv_id"),
        doi=fields.get("doi"),
        external_ids=external_ids or None,
        title=fields["title"],
        authors=fields.get("authors"),
        affiliations=fields.get("affiliations"),
        abstract=fields.get("abstract"),
        year=fields.get("year"),
        venue=fields.get("venue"),
        url=fields.get("url"),
        published_at=fields.get("published_at"),
    )
    session.add(paper)
    await session.flush()
    return paper


class ManualAddResult(NamedTuple):
    """手动添加结果：paper + 是否新建了内容池行（决定是否要启动后台补全任务）。"""

    paper: Paper
    created: bool  # True=新建池行；False=池命中（论文已存在）


async def resolve_or_create_pool_paper(
    session: AsyncSession,
    *,
    arxiv_id: str | None = None,
    doi: str | None = None,
    corpus_id: str | None = None,
    bibtex: str | None = None,
    title: str | None = None,
    pmid: str | None = None,
) -> ManualAddResult:
    """个人补充入库的公共链路：先查全局内容池，命中直接复用；未命中才抓取解析入池。

    **不建任何 library_papers 成员行**（「在池但不在任何库」是合法状态，§3.5）；解析计费
    按现有归因规则记调用用户。新建池行只落元数据，PDF 下载 / 全文抽取 / 向量化交给后台
    任务 enrich_paper。仅给标题且池中查不到时无法抓取（ParseFailedError → 路由映射 422）。
    课题书架 import 与个人库手动添加共用这一条链路；调用方负责收尾 commit。
    """
    normalized_arxiv = normalize_arxiv_id(arxiv_id) if arxiv_id else None
    clean_doi = doi.strip().removeprefix("https://doi.org/") if doi else None
    paper = await find_pool_paper(
        session,
        arxiv_id=normalized_arxiv,
        doi=clean_doi,
        dedup_key=dedup_key_for(arxiv_id=normalized_arxiv, doi=clean_doi, title=title),
    )
    if paper is None and title and title.strip():
        # 标题兜底：池键掺年份/首作者，纯标题哈希未必命中 → 退回大小写不敏感精确匹配
        stmt = select(Paper).where(func.lower(Paper.title) == title.strip().lower()).limit(1)
        paper = (await session.execute(stmt)).scalars().first()
    if paper is not None:
        return ManualAddResult(paper=paper, created=False)
    if not (
        normalized_arxiv
        or clean_doi
        or (pmid and pmid.strip())
        or (corpus_id and corpus_id.strip())
        or (bibtex and bibtex.strip())
    ):
        raise ParseFailedError.coded("title_not_found")
    fields = await resolve_fields(
        arxiv_id=arxiv_id, doi=doi, corpus_id=corpus_id, bibtex=bibtex, pmid=pmid
    )
    # 解析出的规范 id 再查一次池（输入可能是版本号 / 别名，bibtex 里也可能带 DOI）
    paper = await find_pool_paper(
        session,
        arxiv_id=fields.get("arxiv_id"),
        doi=fields.get("doi"),
        dedup_key=pool_dedup_key(
            arxiv_id=fields.get("arxiv_id"),
            doi=fields.get("doi"),
            title=fields["title"],
            year=fields.get("year"),
            authors=fields.get("authors"),
        ),
    )
    if paper is not None:
        return ManualAddResult(paper=paper, created=False)
    paper = await create_pool_paper_stub(session, fields=fields)
    return ManualAddResult(paper=paper, created=True)


async def add_manual_paper(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    arxiv_id: str | None = None,
    doi: str | None = None,
    corpus_id: str | None = None,
    bibtex: str | None = None,
    pmid: str | None = None,
) -> ManualAddResult:
    """手动添加一篇文献到课题起源库（source=manual，成员行 status=included）。

    只做同步的解析 + 去重 + 建行；PDF 下载/全文抽取/向量化/打分由后台任务完成。
    """
    # 人工导入落在课题起源库上；课题必须有一个可解析的库（隐式库常态存在）
    library = await get_library_for_project(session, project_id)
    if library is None:
        raise ParseFailedError.coded("no_library")
    return await add_manual_paper_to_library(
        session,
        library=library,
        arxiv_id=arxiv_id,
        doi=doi,
        corpus_id=corpus_id,
        bibtex=bibtex,
        pmid=pmid,
        project_id=project_id,
    )


async def add_manual_paper_to_library(
    session: AsyncSession,
    *,
    library: Any,
    arxiv_id: str | None = None,
    doi: str | None = None,
    corpus_id: str | None = None,
    bibtex: str | None = None,
    project_id: uuid.UUID | None = None,
    pmid: str | None = None,
) -> ManualAddResult:
    """手动添加一篇文献到**指定库**（库工作台入口，含独立库 project_id=None）。

    - 先查全局内容池（arxiv/doi/dedup_key）：池中已有则只建成员行（pool hit，
      跳过解析下载）；本库已有成员行 → DuplicatePaperError（路由映射 409）
    - 解析失败 → ParseFailedError（路由映射 422）
    - 新论文只落元数据行；PDF 下载/全文抽取/向量化/打分由后台任务补全
    project_id 仅用于 LLM 记账归因（补机构等），独立库为空。
    """
    fields = await resolve_fields(
        arxiv_id=arxiv_id, doi=doi, corpus_id=corpus_id, bibtex=bibtex, pmid=pmid
    )
    dedup_key = pool_dedup_key(
        arxiv_id=fields.get("arxiv_id"),
        doi=fields.get("doi"),
        title=fields["title"],
        year=fields.get("year"),
        authors=fields.get("authors"),
    )
    pooled = await find_pool_paper(
        session, arxiv_id=fields.get("arxiv_id"), doi=fields.get("doi"), dedup_key=dedup_key
    )
    if pooled is not None:
        if await get_membership(session, library_id=library.id, paper_id=pooled.id) is not None:
            raise DuplicatePaperError(pooled.id)
        logger.info("paper pool hit for manual import: %s", pooled.id)
        await ensure_membership(
            session, library_id=library.id, paper_id=pooled.id, status="included"
        )
        await session.commit()
        await session.refresh(pooled)
        return ManualAddResult(paper=pooled, created=False)

    paper = await create_pool_paper_stub(session, fields=fields)
    await ensure_membership(session, library_id=library.id, paper_id=paper.id, status="included")
    await session.commit()
    await session.refresh(paper)
    return ManualAddResult(paper=paper, created=True)
