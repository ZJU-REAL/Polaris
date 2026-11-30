"""论文 / 概念 / 检索 / 标签 / AI 伴读 schema（docs/task-system.md §7）。"""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class AuthorRead(BaseModel):
    name: str
    # 该作者最可能的所属机构（OpenAlex 结构化 / LLM 从标题页尽力对应；可能为空）
    affiliations: list[str] = []


def _normalize_authors(value: Any) -> list[dict[str, Any]]:
    """兼容历史数据：字符串列表 → [{"name": ...}]；保留每位作者的机构映射。"""
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            normalized.append({"name": item})
        elif isinstance(item, dict) and item.get("name"):
            affs = item.get("affiliations")
            normalized.append(
                {
                    "name": str(item["name"]),
                    "affiliations": [str(a) for a in affs if a] if isinstance(affs, list) else [],
                }
            )
    return normalized


class PaperFulltext(BaseModel):
    """这篇论文手里有什么：PDF、哪种正文、是不是正在抽取。

    以前这件事分在两处、口径不同：``pdf_available`` / 索引状态看论文行上的路径与分段，
    PDF 资产与内容版本表看另一套。这里把两边合成一个答案。

    - ``pdf``：论文行上有 PDF，或者有一份就绪的 PDF 资产；
    - ``text``：``full`` = 有抽取出的全文（论文行上的全文、就绪的内容版本或按全文切的
      分段）；``abstract`` = 只有标题 + 摘要；``none`` = 连摘要都没有；
    - ``extracting``：有内容版本还在排队 / 解析，或者这篇论文的后台补全正在跑。
    """

    pdf: bool = False
    text: Literal["none", "abstract", "full"] = "none"
    extracting: bool = False


class PaperRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # 本次访问解析出的课题上下文；池级可达（书架/个人库）的无库论文可为 null
    project_id: uuid.UUID | None
    # 本次访问解析出的**文献库**（成员行所属库）；池级可达的无库论文为 null。
    # 前端凭此定位「这篇属于哪个库」（返回文献库按钮 / [[双链]] 落点），不再靠
    # project_id 反查——库与课题解耦后 project_id 只是历史溯源指针。
    library_id: uuid.UUID | None = None
    title: str
    authors: list[AuthorRead] = []
    affiliations: list[str] = []  # 发表机构（LLM 从全文解析，OpenAlex 兜底；可能为空）
    year: int | None
    venue: str | None
    arxiv_id: str | None
    doi: str | None
    url: str | None
    published_at: datetime | None
    relevance_score: float | None
    status: str
    # 回收站原因（status=excluded 时有值）：irrelevant 相关性不足 | manual 手动删除
    trash_reason: str | None = None
    tldr: str | None
    has_wiki: bool = False
    created_at: datetime  # 入库时间
    compiled_at: datetime | None = None  # wiki 编译时间；未编译为 null
    compiled_model: str | None = None  # 编译所用模型名；未编译/存量数据为 null
    # 以下字段不来自 ORM 属性，由 service 层聚合查询后回填（见 papers.paper_extras_map）
    tags: list[str] = []  # 库标签（共享）：本次浏览的库里打的；无库上下文时为空
    my_tags: list[str] = []  # 个人标签：只有本人看得到、改得了
    starred: bool = False  # 当前用户视角
    reading_status: str = "unread"  # 当前用户视角：unread | reading | read
    note_count: int = 0
    fulltext: PaperFulltext = PaperFulltext()  # 由 papers.paper_extras_map 回填

    @field_validator("authors", mode="before")
    @classmethod
    def _authors(cls, v: Any) -> list[dict[str, str]]:
        return _normalize_authors(v)

    @field_validator("affiliations", mode="before")
    @classmethod
    def _affiliations(cls, v: Any) -> list[str]:
        return [str(x) for x in v] if isinstance(v, list) else []


class PaperConceptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    category: str | None


class PaperFigure(BaseModel):
    """论文图（docs/task-system.md §7）；图片经 GET /papers/{id}/figures/{index}/image 取。"""

    index: int
    page: int
    width: int
    height: int
    caption: str | None = None
    # motivation | method | architecture | experiment | other；旧数据/未注释为 null
    kind: str | None = None
    important: bool = False


class PaperFiguresResponse(BaseModel):
    figures: list[PaperFigure]


class PaperDetail(PaperRead):
    abstract: str | None
    wiki_content: str | None
    # 解读正文里 [文N·句M] 引用的定位信息（{mode, paper_count, refs}）；没有全文证据
    # 为 null。和正文分开给：正文只放给人看的内容（#873）
    wiki_evidence: dict[str, Any] | None = None
    # 最后一次编译解读的人（显示名）；存量数据 / 用户已删为 null。重新编译前提示用
    compiled_by_name: str | None = None
    pdf_available: bool = False
    concepts: list[PaperConceptRead] = []
    figures: list[PaperFigure] = []
    # 手动添加后启动的后台补全任务 id（下载/抽取/向量化/打分）；无需补全时为 null。
    # 前端凭此订阅 GET /paper-tasks/{task_id}/events 显示分阶段进度。
    task_id: str | None = None

    @field_validator("figures", mode="before")
    @classmethod
    def _figures(cls, v: Any) -> Any:
        return v or []


class PaperCitationItem(BaseModel):
    """一条引文边（详情页引文列表项）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ref_index: int
    cited_ref_raw: str
    context: str | None = None
    intent: str | None = None  # background|method|comparison|support|contrast；未分类为 null
    confidence: float | None = None
    cited_paper_id: uuid.UUID | None = None  # 池内对齐命中时给（前端可跳转）
    cited_paper_title: str | None = None


class PaperCitationGroup(BaseModel):
    intent: str | None  # null = 还没分类那组
    items: list[PaperCitationItem]


class PaperCitationsRead(BaseModel):
    """按意图分组的引文列表（#639；分组聚合在后端做，前端拿来即渲染）。"""

    total: int
    groups: list[PaperCitationGroup]


class PaperExtractionRead(BaseModel):
    """一份结构化抽取产物（#661；详情页「结构化摘要」折叠区的数据）。

    payload 只含抽到的字段（空字段不带键，前端据此不渲染空段落）。"""

    model_config = ConfigDict(from_attributes=True)

    schema_id: str
    payload: dict[str, Any]
    confidence: float | None = None
    # {"model", "stage", "version"}：产物溯源（哪个模型、哪个环节、schema 第几版）
    stage_meta: dict[str, Any] | None = None
    updated_at: datetime


class VectorStatusRead(BaseModel):
    """一种向量的状态（前端红绿点 + 悬浮显示构建时间与模型名）。

    ``built`` 只认**当前向量模型**建的向量。换过模型之后旧向量检索用不上，此时
    ``built=false, stale=true``——前端据此显示「待重建」黄点，与「从没建过」的红点
    区别开，否则换完模型满屏红点，看着像数据丢了。
    """

    built: bool
    built_at: datetime | None = None  # 存量数据没记过，为 null
    model: str | None = None  # 构建所用嵌入模型名；存量数据为 null
    stale: bool = False  # 建过、但出自换掉的旧模型，等重建


class PaperIndexStatusRead(BaseModel):
    """单篇论文的索引状态（docs/task-system.md §7（原 api-lit.md §9））。"""

    paper_vector: VectorStatusRead  # 论文级向量（标题+作者+摘要）
    chunk_vector: VectorStatusRead  # 分块向量（文献对话检索底座）
    chunk_count: int = 0
    embedded_chunk_count: int = 0
    has_fulltext: bool = False
    # 分段来源：fulltext=按 PDF 全文切 | abstract=无全文时的标题+摘要兜底块 | null=还没分段
    chunk_source: str | None = None


class PaperIndexRebuild(BaseModel):
    """要重建哪些向量；默认两种都建。"""

    paper_vector: bool = True
    chunks: bool = True


class PaperUpdate(BaseModel):
    """人工纳入/排除。"""

    status: Literal["included", "excluded"] | None = None


class PaperListPage(BaseModel):
    items: list[PaperRead]
    total: int
    page: int
    size: int


class PaperPdfUrlIn(BaseModel):
    """按公开链接补 PDF。链接本身的安全校验在服务层（见 literature/pdf_source.py）。"""

    url: str = Field(min_length=1, max_length=2048)


class PaperManualCreate(BaseModel):
    """手动添加文献：arxiv_id / doi / pmid / corpus_id / bibtex 五选一。"""

    arxiv_id: str | None = None
    doi: str | None = None
    pmid: str | None = None
    corpus_id: str | None = None
    bibtex: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "PaperManualCreate":
        provided = [
            v
            for v in (self.arxiv_id, self.doi, self.pmid, self.corpus_id, self.bibtex)
            if v and v.strip()
        ]
        if len(provided) != 1:
            raise ValueError("arxiv_id / doi / pmid / corpus_id / bibtex 必须且只能填一个")
        return self


class PaperManualBatchCreate(BaseModel):
    """批量手动添加文献；每项仍遵守四来源互斥规则。"""

    items: list[PaperManualCreate] = Field(min_length=1, max_length=50)


class PaperManualBatchTaskRead(BaseModel):
    """批量导入任务已受理；逐项结果通过 paper-task SSE 返回。"""

    task_id: str
    total: int


class ResolvedPaperBatchCreate(BaseModel):
    """批量解析锚点论文元数据（只读，不入库）。

    ``refs`` 是任意标识（arXiv 编号 / DOI / PMID，含链接写法，#821）；``arxiv_ids``
    是它出现之前的旧入口，保留给存量调用。两者给一个。
    """

    arxiv_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)
    refs: list[str] | None = Field(default=None, min_length=1, max_length=50)

    @model_validator(mode="after")
    def _one_of(self) -> "ResolvedPaperBatchCreate":
        if not (self.arxiv_ids or self.refs):
            raise ValueError("arxiv_ids / refs 给一个")
        return self


class ResolvedPaperBatchItem(BaseModel):
    index: int
    #: 标识类型：arxiv / doi / pmid；认不出时为 None（error 说明原因）
    kind: str | None = None
    arxiv_id: str = ""
    doi: str | None = None
    pmid: str | None = None
    title: str = ""
    year: int | None = None
    authors: list[str] = []
    error: str | None = None


class ResolvedPaperBatchRead(BaseModel):
    items: list[ResolvedPaperBatchItem]


class PaperBatchIds(BaseModel):
    """批量操作（删除/导出）的论文 id 列表。"""

    paper_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    # 批量删除：默认软删（移入回收站，可召回）；true = 彻底删除
    hard: bool = False


class PaperTagsUpdate(BaseModel):
    """整组覆盖论文标签；空数组=清空。"""

    names: list[str]


class TagRead(BaseModel):
    id: uuid.UUID
    name: str
    paper_count: int = 0


class PaperMyTagsUpdate(BaseModel):
    """整组覆盖当前用户对这篇的个人标签；空数组=清空。"""

    names: list[str]


class PaperMyTagsRead(BaseModel):
    my_tags: list[str] = []


class MyTagRead(BaseModel):
    """「我的所有标签」一行（个人标签没有独立实体，所以只有名字 + 篇数）。"""

    name: str
    paper_count: int = 0


class PaperMyMetaUpdate(BaseModel):
    """个人状态：星标 / 阅读状态（只更新提供的字段）。"""

    starred: bool | None = None
    reading_status: Literal["unread", "reading", "read"] | None = None


class PaperMyMetaRead(BaseModel):
    starred: bool
    reading_status: str


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    # assistant 轮：这一轮的 [n] 编号分别指哪几篇论文（按编号顺序）。上下文每轮都会
    # 重新检索、重新编号，所以历史里的 [1] 和本轮的 [1] 往往不是同一篇——不带上它，
    # 模型要么答不出「这篇文章」是谁，要么按本轮编号张冠李戴。
    cited_paper_ids: list[uuid.UUID] = []


class PaperChatRequest(BaseModel):
    """AI 伴读：无状态，历史对话由前端携带（最多最近 10 轮）。"""

    question: str = Field(min_length=1)
    history: list[ChatTurn] = []
    # 用户在 / 选择器里挑中的「其他文献」：伴读会检索这些论文的相关片段作为对比/参考上下文。
    context_paper_ids: list[uuid.UUID] = []


class ConceptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # 概念本身不属于任何库（全平台一份）；下面两个是**本次访问的作用域**，供前端
    # 「点进去回哪个库」用：列表按请求的课题/库回填，详情按用到它的论文推导，可为空。
    project_id: uuid.UUID | None
    library_id: uuid.UUID | None = None
    name: str
    category: str | None
    definition: str | None
    paper_count: int = 0


class ConceptPaperRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    year: int | None


class ConceptRelatedRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class ConceptDetail(ConceptRead):
    wiki_content: str | None
    papers: list[ConceptPaperRead] = []
    related: list[ConceptRelatedRead] = []


class ExtractionBackfillRead(BaseModel):
    """按库补抽方法卡与研究缺口（/libraries/{id}/extractions/backfill）。

    - ``task_id``：正在跑的回填任务（进度走 /paper-tasks/{task_id}/events）；没有为空。
    - ``pending``：有全文、但方法卡或缺口台账还没抽的库内论文数（0 = 没有可补的）。
    - ``with_fulltext``：有全文的库内论文数（0 = 先得拿到全文）。
    """

    task_id: str | None = None
    running: bool = False
    pending: int = 0
    with_fulltext: int = 0


class ConceptRelinkResult(BaseModel):
    """全库概念补建结果（POST /projects/{id}/concepts/relink）。"""

    papers: int
    concepts_created: int
    links_created: int
    new_concepts: list[str] = []
    # 回填的占位概念数（此前批量截断/失败留下的「定义待补充」重新拿到定义）
    concepts_backfilled: int = 0
    # 同步清理：删除的陈旧关联数 / 删除的零引用概念数（引用计数含回收站论文）
    links_removed: int = 0
    concepts_removed: int = 0
    # 本次转正的概念：新词条先记候选，被 ≥2 篇论文用到才复核进概念库并生成定义
    # （concepts_created 里绝大多数是还看不见的候选，前端要报数就报这个）
    concepts_promoted: int = 0
    promoted_concepts: list[str] = []
    # 本次被判定「根本不是概念」而下架的（fig:1、编号、半句话……）
    concepts_rejected: int = 0
    rejected_concepts: list[str] = []


class ScoredPaper(PaperRead):
    score: float


class ScoredConcept(ConceptRead):
    score: float


class SearchResponse(BaseModel):
    papers: list[ScoredPaper]
    concepts: list[ScoredConcept]
    mode_used: Literal["keyword", "semantic"]
    reranked: bool = False  # semantic 模式下 rerank 是否成功（失败降级为纯向量分）


class CollectingLibraryRead(BaseModel):
    """收录了某篇论文的文献库（带相关度分）。"""

    library_id: uuid.UUID
    name: str
    status: str
    relevance_score: float | None = None
