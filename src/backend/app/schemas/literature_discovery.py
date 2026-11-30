"""文献发现领域 DTO 和来源适配器输入输出合同。"""

import uuid
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LiteratureSearchRequest(BaseModel):
    """创建一次检索运行时保存的用户参数。"""

    requested_count: int | None = Field(default=None, ge=1, le=200)
    candidate_budget: int | None = Field(default=None, ge=1, le=1000)
    start_year: int | None = Field(default=None, ge=1800, le=3000)
    end_year: int | None = Field(default=None, ge=1800, le=3000)
    topic: str = Field(min_length=1, max_length=4000)
    query_plan: dict[str, Any] | None = None
    source_config: dict[str, Any] | None = None
    model_version: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def validate_year_window(self) -> "LiteratureSearchRequest":
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.start_year > self.end_year
        ):
            raise ValueError("start_year must not be greater than end_year")
        return self


class LiteratureCandidate(BaseModel):
    """跨来源统一候选字段；来源原始字段放在 metadata 中。"""

    source: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=20_000)
    abstract: str | None = None
    authors: list[dict[str, Any]] = Field(default_factory=list)
    year: int | None = None
    venue: str | None = Field(default=None, max_length=512)
    doi: str | None = Field(default=None, max_length=255)
    pmid: str | None = Field(default=None, max_length=64)
    arxiv_id: str | None = Field(default=None, max_length=64)
    semantic_scholar_id: str | None = Field(default=None, max_length=128)
    url: str | None = Field(default=None, max_length=2048)
    pdf_url: str | None = Field(default=None, max_length=2048)
    oa_status: str | None = Field(default=None, max_length=32)
    citation_count: int | None = Field(default=None, ge=0)
    scores: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class SourceSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    start_year: int | None = Field(default=None, ge=1800, le=3000)
    end_year: int | None = Field(default=None, ge=1800, le=3000)
    limit: int = Field(default=50, ge=1, le=1000)
    cursor: str | None = Field(default=None, max_length=512)


class SourceSearchPage(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    items: list[LiteratureCandidate] = Field(default_factory=list)
    next_cursor: str | None = None
    fetched_count: int = Field(default=0, ge=0)


class SourceAdapter(Protocol):
    """真实来源客户端需要实现的最小异步合同。

    ``search`` 是唯一必选能力。其余能力**按源自愿实现**，调用方用
    ``hasattr`` 探测（源注册表 services/literature/sources.py 的内置源
    即范本），签名约定如下：

    - ``fetch_new(category) -> (entries, batch_at)``：当天新公告增量池
      （每日推送的供给面；目前只有 arXiv 有「当天公告」这个概念）。
    - ``resolve(kind, value) -> record | None``：按外部标识解析元数据，
      kind ∈ {"arxiv", "doi", "corpus_id", …}；能解析哪些 kind 在注册表
      的 ``resolve_kinds`` 元数据里声明，级联顺序由 ``resolve_priority``
      决定（paper_import 的 arXiv → OpenAlex 兜底级联从这里派生）。
    - ``download_pdf(paper_ref) -> bytes``：按源内标识取 PDF 原文。
    - ``snowball(paper_ref) -> records``：引文扩展（参考文献 + 施引文献）。

    能力方法返回**源原生记录形状**，不做跨源归一化——归一化只发生在
    ``search`` 的 LiteratureCandidate 出口；这是既有调用点字节等价的前提。
    """

    name: str

    async def search(self, request: SourceSearchRequest) -> SourceSearchPage: ...


class SearchRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    library_id: uuid.UUID
    created_by: uuid.UUID | None
    status: Literal["queued", "running", "completed", "partial", "failed", "cancelled"]
    requested_count: int
    candidate_budget: int
    start_year: int | None
    end_year: int | None
    topic: str
    query_plan: dict[str, Any] | None
    source_config: dict[str, Any] | None
    model_version: str | None
    trigger: Literal["manual", "scheduled"]
    schedule_version: int | None
    scheduled_for: datetime | None
    progress: dict[str, Any] | None
    error_summary: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SourceAttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    source: str
    status: Literal["pending", "running", "completed", "partial", "failed", "skipped"]
    query: str | None
    cursor: str | None
    requested_count: int | None
    fetched_count: int
    accepted_count: int
    retryable: bool
    error_code: str | None
    error_detail: str | None
    metadata_snapshot: dict[str, Any] | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SearchHitRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    paper_id: uuid.UUID | None
    status: Literal["candidate", "promoted", "dismissed"]
    source: str
    dedup_key: str
    title: str
    abstract: str | None
    authors: list[dict[str, Any]] | None
    year: int | None
    venue: str | None
    doi: str | None
    pmid: str | None
    arxiv_id: str | None
    semantic_scholar_id: str | None
    url: str | None
    pdf_url: str | None
    oa_status: str | None
    citation_count: int | None
    scores: dict[str, Any] | None
    venue_metric_snapshot: dict[str, Any] | None
    metadata_snapshot: dict[str, Any] | None
    promoted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # 推荐理由：给人看的短句（按请求语言渲染），以及它们的 code + 参数；打分的数字
    # 在 score_breakdown（{维度: {value, weight}}）。scores.reasons 也换成这几句短句，
    # 不再是打分公式（老界面直接读它）。见 services/literature/hit_reasons.py。
    reasons: list[str] = Field(default_factory=list)
    reasons_i18n: list[dict[str, Any]] = Field(default_factory=list)
    score_breakdown: dict[str, dict[str, float]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _readable_reasons(self) -> "SearchHitRead":
        from app.services.literature.hit_reasons import hit_reason_view

        # 响应序列化会把已经算好的出参再校验一遍：那时 scores.reasons 已是短句、公式
        # 里的权重已经不在了，再算一次会丢掉 code 和权重——算过就不再算
        if self.reasons or self.reasons_i18n or self.score_breakdown:
            return self
        view = hit_reason_view(
            self.scores,
            citation_count=self.citation_count,
            year=self.year,
            metadata=self.metadata_snapshot,
        )
        self.reasons = view["reasons"]
        self.reasons_i18n = view["reasons_i18n"]
        self.score_breakdown = view["score_breakdown"]
        if isinstance(self.scores, dict):
            self.scores = {**self.scores, "reasons": list(self.reasons)}
        return self


class SearchHitPage(BaseModel):
    items: list[SearchHitRead]
    total: int
    page: int
    size: int
    sort: str


class OaCacheRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    hit_id: uuid.UUID
    status: str
    source_url: str | None
    final_url: str | None
    source: str | None
    blob_id: uuid.UUID | None
    sha256: str | None
    byte_size: int | None
    verification: dict[str, Any] | None
    error_code: str | None
    error_detail: str | None
    attempt_count: int
    downloaded_at: datetime | None
    created_at: datetime
    updated_at: datetime


class OaCacheBatchRequest(BaseModel):
    hit_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class PromoteHitsRequest(BaseModel):
    hit_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class SearchRunDetail(SearchRunRead):
    source_attempts: list[SourceAttemptRead]


class SearchRunPage(BaseModel):
    items: list[SearchRunRead]
    total: int
    page: int
    size: int


class LiteratureDiscoveryScheduleUpdate(BaseModel):
    enabled: bool = False
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    hour: int = Field(default=1, ge=0, le=23)
    minute: int = Field(default=30, ge=0, le=59)
    requested_count: int = Field(default=50, ge=1, le=200)
    candidate_budget: int = Field(default=200, ge=1, le=1000)
    start_year: int | None = Field(default=None, ge=1800, le=3000)
    end_year: int | None = Field(default=None, ge=1800, le=3000)

    @model_validator(mode="after")
    def validate_schedule_window(self) -> "LiteratureDiscoveryScheduleUpdate":
        if self.candidate_budget < self.requested_count:
            raise ValueError("candidate_budget must not be less than requested_count")
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.start_year > self.end_year
        ):
            raise ValueError("start_year must not be greater than end_year")
        return self


class LiteratureDiscoveryScheduleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    library_id: uuid.UUID
    enabled: bool
    timezone: str
    hour: int
    minute: int
    requested_count: int
    candidate_budget: int
    start_year: int | None
    end_year: int | None
    config_version: int
    created_by: uuid.UUID | None
    next_run_at: datetime | None
    last_run_id: uuid.UUID | None
    last_enqueued_at: datetime | None
    last_error_code: str | None
    created_at: datetime
    updated_at: datetime


class LiteratureTranslationRequest(BaseModel):
    target_language: str = Field(default="zh-CN", min_length=2, max_length=32)


class LiteratureTranslationBatchRequest(LiteratureTranslationRequest):
    hit_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class LiteratureTranslationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    hit_id: uuid.UUID
    target_language: str
    source_hash: str
    model_version: str
    status: Literal["queued", "running", "ready", "failed"]
    translated_fields: dict[str, Any] | None
    error_code: str | None
    attempt_count: int
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
