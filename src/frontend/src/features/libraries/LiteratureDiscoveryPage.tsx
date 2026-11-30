import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { Icon } from '../../components/ui/Icon';
import { toast } from '../../components/ui/Toast';
import {
  api,
  type LiteratureOaCache,
  type LiteratureSearchHit,
  type LiteratureSearchRunDetail,
  type LiteratureTranslation,
} from '../../lib/api';
import { errorText } from '../../lib/errors';
import { tr } from '../../lib/i18n';
import {
  dispatchablePolarisExtensionPapers,
  dispatchPolarisExtensionBatch,
  extensionDeliveryAvailable,
  type PolarisExtensionPaper,
} from '../../lib/polaris-extension';
import { StatusDot } from '../voyages/shared/StatusDot';
import './discovery.css';

/* ============================================================
   「找论文 → 关键词 → 先列出来我挑」的结果。嵌在找论文页里，和论文列表同一个样子：

     一行状态（检索中 / 完成，从哪几个来源各拿到多少）
     一行工具（全选 · 在结果里搜 · 全部 / 未加入 / 已加入 · 排序）
     安静的论文行：标题、作者 · 年 · 期刊 · 引用 · 匹配度、两行摘要；
       点一行展开：完整摘要、推荐理由、链接、翻译
     选了几篇后底下出现一条操作栏：加入文献库（唯一主按钮）/ 下载 PDF / 译为中文
   ============================================================ */

const TERMINAL = new Set(['completed', 'partial', 'failed', 'cancelled']);
const PAGE_SIZE = 20;

type HitSort = 'relevance' | 'novelty' | 'impact' | 'recent' | 'title';
type HitFilter = '' | 'candidate' | 'promoted';

const SOURCE_LABELS: Record<string, string> = {
  arxiv: 'arXiv',
  pubmed: 'PubMed',
  europepmc: 'Europe PMC',
  openalex: 'OpenAlex',
  semantic: 'Semantic Scholar',
  crossref: 'Crossref',
  sciverse: 'Sciverse',
  unpaywall: 'Unpaywall',
  core: 'CORE',
  hal: 'HAL',
  base: 'BASE',
};

function numeric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function percentage(value: unknown): number | null {
  const number = numeric(value);
  if (number === null) return null;
  return Math.round(Math.max(0, Math.min(1, number)) * 100);
}

function sourceName(value: string): string {
  return SOURCE_LABELS[value.toLowerCase()] ?? value;
}

function authorList(hit: LiteratureSearchHit): string[] {
  return (hit.authors ?? []).flatMap((author) => {
    const name = author.name ?? author.display_name ?? author.author_name;
    return typeof name === 'string' && name.trim() ? [name.trim()] : [];
  });
}

function shortAuthorNames(hit: LiteratureSearchHit): string {
  const names = authorList(hit);
  if (!names.length) return '';
  if (names.length <= 2) return names.join(tr('、', ', '));
  return tr(`${names[0]} 等`, `${names[0]} et al.`);
}

/**
 * 推荐理由：模型写的话才给人看。引擎在没有模型理由时会把打分公式原样塞进来
 * （「relevance=0.187 (weight=0.450) · …」），那不是理由，不显示。
 */
export function readableReasons(hit: Pick<LiteratureSearchHit, 'scores'>): string[] {
  const raw = hit.scores?.reasons;
  const list = Array.isArray(raw)
    ? raw.map(String)
    : [hit.scores?.rationale ?? hit.scores?.reason].filter((x): x is string => typeof x === 'string');
  return list
    .flatMap((r) => r.split(/\s+·\s+/))
    .map((r) => r.trim())
    .filter((r) => r.length > 0 && !/\b[a-z_]+\s*=\s*-?\d/i.test(r));
}

function translatedFields(translation: LiteratureTranslation | undefined) {
  return translation?.status === 'ready' ? translation.translated_fields : null;
}

/** 检索中的一句话：在查哪个来源、第几条检索式；排序时说在排几篇。 */
function progressLine(run: LiteratureSearchRunDetail): string {
  const progress = run.progress ?? {};
  const phase = String(progress.phase ?? run.status);
  if (phase === 'queued' || run.status === 'queued') return tr('排队中', 'Waiting to start');
  if (phase === 'retrieving') {
    const source = typeof progress.source === 'string' ? sourceName(progress.source) : null;
    const done = numeric(progress.query_completed);
    const total = numeric(progress.query_total);
    const step = done !== null && total ? tr(`（${done}/${total}）`, ` (${done} of ${total})`) : '';
    return source ? tr(`正在查 ${source}${step}`, `Searching ${source}${step}`) : tr('正在查各个来源', 'Searching the sources');
  }
  if (phase === 'ranking') {
    const count = numeric(progress.pending_rerank) ?? numeric(progress.deduplicated);
    return count !== null ? tr(`正在给 ${count} 篇排序`, `Ranking ${count} papers`) : tr('正在排序', 'Ranking');
  }
  return tr('正在准备', 'Preparing');
}

function progressPercent(run: LiteratureSearchRunDetail): number {
  const progress = run.progress ?? {};
  const explicit = numeric(progress.percent);
  if (explicit !== null) return Math.round(Math.max(0, Math.min(100, explicit)));
  const phase = String(progress.phase ?? run.status);
  if (phase === 'queued') return 4;
  if (phase === 'retrieving') {
    const done = numeric(progress.query_completed) ?? 0;
    const total = numeric(progress.query_total) ?? 0;
    return total > 0 ? Math.round(8 + (done / total) * 57) : 12;
  }
  if (phase === 'ranking') return numeric(progress.pending_rerank) === 0 ? 88 : 74;
  return 10;
}

export function eligibleExtensionHits(
  hits: LiteratureSearchHit[],
  selected: ReadonlySet<string>,
  oaCache: ReadonlyMap<string, LiteratureOaCache>,
): LiteratureSearchHit[] {
  return hits.filter((hit) => (
    selected.has(hit.id)
    && hit.status === 'promoted'
    && !!hit.paper_id
    && oaCache.get(hit.id)?.status !== 'ready'
  ));
}

/** 一次检索的状态：运行中一行 + 细进度条；结束后一句话说清从哪儿拿到多少、留下几篇。 */
function RunStatus({ run, onCancel, cancelling }: { run: LiteratureSearchRunDetail; onCancel: () => void; cancelling: boolean }) {
  const running = !TERMINAL.has(run.status);
  const attempts = run.source_attempts;
  const fromLine = attempts
    .filter((a) => a.status !== 'failed')
    .map((a) => `${sourceName(a.source)} ${a.accepted_count}`)
    .join(tr('、', ', '));
  const failedSources = attempts.filter((a) => a.status === 'failed').map((a) => sourceName(a.source));
  const returned = numeric(run.progress?.returned_count);
  const years = run.start_year || run.end_year ? `${run.start_year ?? '…'}–${run.end_year ?? '…'}` : '';
  const tone = run.status === 'failed' ? 'err' : run.status === 'cancelled' ? 'idle' : running ? 'active' : 'ok';
  const label = running
    ? progressLine(run)
    : run.status === 'failed'
      ? tr('没能检索', 'Search failed')
      : run.status === 'cancelled'
        ? tr('已取消', 'Cancelled')
        : tr('检索完成', 'Search finished');
  return (
    <div className="dr-status" data-testid="discover-status">
      <div className="dr-status-line">
        <StatusDot tone={tone} label={label} />
        {!running && fromLine && (
          <span className="dr-status-text">
            {returned !== null
              ? tr(`从 ${fromLine} 条里挑出 ${returned} 篇`, `${returned} picked from ${fromLine}`)
              : tr(`来源：${fromLine} 条`, `From ${fromLine}`)}
            {years && ` · ${years}`}
          </span>
        )}
        {running && (
          <button type="button" className="btn btn-plain xs" style={{ marginLeft: 'auto' }} disabled={cancelling} onClick={onCancel}>
            {tr('取消', 'Cancel')}
          </button>
        )}
      </div>
      {running && (
        <div className="dr-bar" aria-hidden>
          <i style={{ width: `${progressPercent(run)}%` }} />
        </div>
      )}
      {failedSources.length > 0 && (
        <div className="dr-status-warn">
          {tr(`${failedSources.join('、')} 没有响应，结果里不含它们的论文`, `${failedSources.join(', ')} didn’t respond; their papers aren’t included`)}
        </div>
      )}
      {run.status === 'failed' && run.error_summary && <div className="dr-status-warn">{run.error_summary}</div>}
    </div>
  );
}

function HitRow({
  hit,
  checked,
  expanded,
  oa,
  translation,
  translating,
  onToggle,
  onExpand,
  onTranslate,
}: {
  hit: LiteratureSearchHit;
  checked: boolean;
  expanded: boolean;
  oa: LiteratureOaCache | undefined;
  translation: LiteratureTranslation | undefined;
  translating: boolean;
  onToggle: () => void;
  onExpand: () => void;
  onTranslate: () => void;
}) {
  const translated = translatedFields(translation);
  const overall = percentage(hit.scores?.overall);
  // 译文只含人或模型写的理由；没有时用引擎按界面语言写好的那几句
  const reasons = translated?.inclusion_rationale?.length ? translated.inclusion_rationale : readableReasons(hit);
  const abstract = translated?.abstract || hit.abstract;
  // 期刊名常常很长，放最后，截断时丢的是它而不是匹配度和引用数
  const meta = [
    shortAuthorNames(hit),
    hit.year,
    overall !== null ? tr(`匹配度 ${overall}`, `Match ${overall}`) : null,
    hit.citation_count !== null && hit.citation_count > 0
      ? tr(`被引 ${hit.citation_count}`, `${hit.citation_count} citations`)
      : null,
    hit.venue,
  ].filter((x) => x !== null && x !== undefined && x !== '');
  const added = hit.status === 'promoted';
  const pdf = oa?.status === 'ready' ? tr('PDF 已下载', 'PDF saved') : hit.pdf_url ? tr('有开放 PDF', 'Open PDF') : null;
  return (
    <div className={'dr-row' + (checked ? ' is-checked' : '') + (expanded ? ' is-open' : '')} data-testid="discover-row">
      <span className="pl-lead dr-check">
        <input type="checkbox" checked={checked} onChange={onToggle} aria-label={tr('选择这篇', 'Select this paper')} />
      </span>
      <div className="dr-main">
        <button type="button" className="dr-head" aria-expanded={expanded} onClick={onExpand}>
          <span className="pl-title">{translated?.title || hit.title}</span>
          <span className="pl-meta">
            <span className="pl-meta-text">{meta.join(' · ')}</span>
            <span className="pl-meta-marks">
              {added && (
                <span className="pl-mark dr-added">
                  <Icon name="check" size={11} />
                  {tr('已加入', 'Added')}
                </span>
              )}
              {pdf && <span className="pl-mark">{pdf}</span>}
            </span>
          </span>
          {!expanded && (
            <span className={'pl-sum' + (abstract ? '' : ' is-missing')} style={{ ['--pl-sum-lines' as string]: 2 }}>
              {abstract || tr('没有摘要', 'No abstract')}
            </span>
          )}
        </button>
        {expanded && (
          <div className="dr-more" data-testid="discover-more">
            <p className="dr-abstract">{abstract || tr('来源没有给出摘要。', 'The source gave no abstract.')}</p>
            {reasons.length > 0 && (
              <p className="dr-reason">
                <span className="dr-reason-label">{tr('为什么推荐', 'Why it fits')}</span>
                {reasons.join(tr('；', '; '))}
              </p>
            )}
            <div className="dr-links">
              <span className="dr-src">{tr(`来自 ${sourceName(hit.source)}`, `From ${sourceName(hit.source)}`)}</span>
              {hit.doi && (
                <a href={`https://doi.org/${hit.doi}`} target="_blank" rel="noreferrer">
                  DOI {hit.doi}
                </a>
              )}
              {hit.url && (
                <a href={hit.url} target="_blank" rel="noreferrer">
                  {tr('来源页面', 'Source page')}
                </a>
              )}
              {hit.pdf_url && (
                <a href={hit.pdf_url} target="_blank" rel="noreferrer">
                  PDF
                </a>
              )}
              {oa?.status === 'failed' && <span className="dr-warn">{tr('PDF 没能下载', 'The PDF couldn’t be downloaded')}</span>}
              <button type="button" className="btn btn-plain xs" disabled={translating} onClick={onTranslate}>
                {translating ? tr('翻译中…', 'Translating…') : translated ? tr('重新翻译', 'Translate again') : tr('译为中文', 'Translate to Chinese')}
              </button>
              {translation?.status === 'failed' && <span className="dr-warn">{tr('没能翻译', 'Couldn’t translate')}</span>}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export function LiteratureDiscoveryPanel({
  libraryId,
  runId,
}: {
  libraryId: string;
  /** 看哪一次检索（找论文页的记录里点开的那次） */
  runId: string | null;
  /** 旧参数，保留兼容：结果总是嵌在找论文页里 */
  embedded?: boolean;
}) {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<HitFilter>('');
  const [sort, setSort] = useState<HitSort>('relevance');
  const [page, setPage] = useState(1);
  const [translationIds, setTranslationIds] = useState<Set<string>>(new Set());

  useEffect(() => {
    setPage(1);
    setSelected(new Set());
  }, [runId, query, filter, sort]);

  const runQuery = useQuery({
    queryKey: ['literature-run', libraryId, runId],
    queryFn: () => api.getLiteratureRun(libraryId, runId!),
    enabled: !!runId,
    refetchInterval: (state) => {
      const status = state.state.data?.status;
      return status && !TERMINAL.has(status) ? 2_000 : false;
    },
  });
  const live = !!runQuery.data && !TERMINAL.has(runQuery.data.status);
  const hitsQuery = useQuery({
    queryKey: ['literature-hits', libraryId, runId, query, filter, sort, page],
    queryFn: () =>
      api.listLiteratureHits(libraryId, runId!, {
        q: query.trim() || undefined,
        status: filter || undefined,
        sort,
        page,
        size: PAGE_SIZE,
      }),
    enabled: !!runId,
    refetchInterval: live ? 2_000 : false,
  });
  // 筛选上的数字：未加入 / 已加入各拉一条，只看 total
  const countQuery = (status: 'candidate' | 'promoted') => ({
    queryKey: ['literature-hits', libraryId, runId, 'count', status],
    queryFn: () => api.listLiteratureHits(libraryId, runId!, { status, page: 1, size: 1 }),
    enabled: !!runId,
    refetchInterval: live ? 4_000 : (false as const),
  });
  const candidateCount = useQuery(countQuery('candidate')).data?.total;
  const promotedCount = useQuery(countQuery('promoted')).data?.total;

  const oaQuery = useQuery({
    queryKey: ['literature-oa-cache', libraryId, runId],
    queryFn: () => api.listLiteratureOaCache(libraryId, runId!),
    enabled: !!runId,
    refetchInterval: live ? 3_000 : false,
  });
  const oaByHit = useMemo(() => new Map((oaQuery.data ?? []).map((item) => [item.hit_id, item])), [oaQuery.data]);

  const translationQueries = useQueries({
    queries: [...translationIds].map((hitId) => ({
      queryKey: ['literature-translation', libraryId, runId, hitId],
      queryFn: () => api.getLiteratureTranslation(libraryId, runId!, hitId),
      enabled: !!runId,
      retry: false,
      refetchInterval: (state: { state: { data?: LiteratureTranslation } }) => {
        const status = state.state.data?.status;
        return status === 'queued' || status === 'running' ? 1_500 : false;
      },
    })),
  });
  const translations = useMemo(() => {
    const values = new Map<string, LiteratureTranslation>();
    translationQueries.forEach((result) => {
      if (result.data) values.set(result.data.hit_id, result.data);
    });
    return values;
  }, [translationQueries]);

  const invalidateHits = () => void queryClient.invalidateQueries({ queryKey: ['literature-hits', libraryId, runId] });

  const translateMutation = useMutation({
    mutationFn: (hitIds: string[]) => api.translateLiteratureHits(libraryId, runId!, hitIds),
    onSuccess: (rows) => {
      setTranslationIds((old) => new Set([...old, ...rows.map((row) => row.hit_id)]));
      rows.forEach((row) => queryClient.setQueryData(['literature-translation', libraryId, runId, row.hit_id], row));
      toast(tr('正在翻译…', 'Translating…'), 'info');
    },
    onError: (e) => toast(`${tr('没能翻译：', 'Couldn’t translate: ')}${errorText(e)}`, 'error'),
  });
  const promoteMutation = useMutation({
    mutationFn: (hitIds: string[]) => api.promoteLiteratureHits(libraryId, runId!, hitIds),
    onSuccess: (items) => {
      setSelected(new Set());
      invalidateHits();
      void queryClient.invalidateQueries({ queryKey: ['library-papers', libraryId] });
      void queryClient.invalidateQueries({ queryKey: ['papers', libraryId] });
      void queryClient.invalidateQueries({ queryKey: ['library', libraryId] });
      // 文献库页头的篇数来自 ingest-state
      void queryClient.invalidateQueries({ queryKey: ['ingest-state', libraryId] });
      toast(tr(`已加入 ${items.length} 篇`, `Added ${items.length} ${items.length === 1 ? 'paper' : 'papers'}`), 'ok');
    },
    onError: (e) => toast(`${tr('没能加入：', 'Couldn’t add them: ')}${errorText(e)}`, 'error'),
  });
  const cacheMutation = useMutation({
    mutationFn: (hitIds: string[]) => api.cacheLiteratureOaPdfs(libraryId, runId!, hitIds),
    onSuccess: (items) => {
      void queryClient.invalidateQueries({ queryKey: ['literature-oa-cache', libraryId, runId] });
      const ready = items.filter((item) => item.status === 'ready').length;
      toast(
        tr(`下载了 ${ready} 篇 PDF${items.length > ready ? `，${items.length - ready} 篇没能下载` : ''}`, `Saved ${ready} PDFs${items.length > ready ? `; ${items.length - ready} couldn’t be downloaded` : ''}`),
        ready === items.length ? 'ok' : 'info',
      );
    },
    onError: (e) => toast(`${tr('没能下载 PDF：', 'Couldn’t download the PDFs: ')}${errorText(e)}`, 'error'),
  });
  const extensionMutation = useMutation({
    mutationFn: async (items: LiteratureSearchHit[]) => {
      const papers: PolarisExtensionPaper[] = items.map((hit) => ({
        libraryId,
        paperId: hit.paper_id!,
        title: hit.title,
        doi: hit.doi,
        articleUrl: hit.url,
        pdfCandidates: hit.pdf_url ? [{ url: hit.pdf_url, source: hit.source, kind: 'oa' }] : [],
      }));
      const batch = await api.createDownloadBatch(items.map((hit) => ({
        library_id: libraryId,
        paper_id: hit.paper_id!,
        article_url: hit.url,
        pdf_candidates: hit.pdf_url ? [{ url: hit.pdf_url, source: hit.source, kind: 'oa' }] : [],
      })));
      const dispatchable = dispatchablePolarisExtensionPapers(papers, batch.items);
      const acknowledged = dispatchable.length > 0
        ? await dispatchPolarisExtensionBatch({ batchId: batch.id, papers: dispatchable })
        : false;
      return { batch, acknowledged, dispatchedCount: dispatchable.length };
    },
    onSuccess: ({ batch, acknowledged, dispatchedCount }) => {
      setSelected(new Set());
      const skipped = batch.items.filter((item) => item.status === 'skipped').length;
      toast(
        dispatchedCount === 0
          ? tr('所选论文都已有 PDF', 'All selected papers already have PDFs')
          : acknowledged
            ? tr(`已发送 ${batch.item_count} 篇到浏览器扩展${skipped ? `，${skipped} 篇已有 PDF` : ''}`, `Sent ${batch.item_count} papers to the browser extension${skipped ? `. ${skipped} already had PDFs.` : ''}`)
            : tr('已保存，浏览器扩展连上后会领取', 'Saved. The browser extension picks it up when it connects.'),
        dispatchedCount === 0 || acknowledged ? 'ok' : 'info',
      );
    },
    onError: (e) => toast(`${tr('没能发送到浏览器扩展：', 'Couldn’t send to the browser extension: ')}${errorText(e)}`, 'error'),
  });
  const cancelMutation = useMutation({
    mutationFn: () => api.cancelLiteratureRun(libraryId, runId!),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['literature-run', libraryId, runId] }),
    onError: (e) => toast(`${tr('没能取消：', 'Couldn’t cancel: ')}${errorText(e)}`, 'error'),
  });

  if (!runId) return null;

  const hits = hitsQuery.data?.items ?? [];
  const total = hitsQuery.data?.total ?? 0;
  const selectedHits = hits.filter((hit) => selected.has(hit.id));
  const candidateIds = selectedHits.filter((hit) => hit.status === 'candidate').map((hit) => hit.id);
  const pdfIds = selectedHits.filter((hit) => hit.pdf_url && oaByHit.get(hit.id)?.status !== 'ready').map((hit) => hit.id);
  const extensionHits = eligibleExtensionHits(hits, selected, oaByHit);
  const allVisibleSelected = hits.length > 0 && hits.every((hit) => selected.has(hit.id));
  const allCount = (candidateCount ?? 0) + (promotedCount ?? 0);
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const toggleHit = (hitId: string) =>
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(hitId)) next.delete(hitId);
      else next.add(hitId);
      return next;
    });

  return (
    <div className="dr" data-testid="discover">
      {runQuery.data && (
        <RunStatus run={runQuery.data} cancelling={cancelMutation.isPending} onCancel={() => cancelMutation.mutate()} />
      )}

      <div className="dr-tools">
        <input
          type="checkbox"
          className="dr-all"
          checked={allVisibleSelected}
          disabled={hits.length === 0}
          onChange={() => setSelected(allVisibleSelected ? new Set() : new Set(hits.map((hit) => hit.id)))}
          aria-label={tr('全选这一页', 'Select this page')}
          title={tr('全选这一页', 'Select this page')}
        />
        <input
          className="input dr-search"
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={tr('在结果里搜标题、摘要', 'Search these results')}
        />
        <div className="pl-quiet-tabs" role="tablist" aria-label={tr('加入情况', 'Added or not')}>
          {(
            [
              { v: '' as HitFilter, label: tr('全部', 'All'), n: allCount },
              { v: 'candidate' as HitFilter, label: tr('未加入', 'Not added'), n: candidateCount },
              { v: 'promoted' as HitFilter, label: tr('已加入', 'Added'), n: promotedCount },
            ]
          ).map((o) => (
            <button
              key={o.v || 'all'}
              type="button"
              role="tab"
              aria-selected={filter === o.v}
              className={'pl-qtab' + (filter === o.v ? ' is-on' : '')}
              onClick={() => setFilter(o.v)}
            >
              {o.label}
              {o.n !== undefined && <span className="lw-count">{o.n}</span>}
            </button>
          ))}
        </div>
        <select className="pl-sort" value={sort} onChange={(e) => setSort(e.target.value as HitSort)} aria-label={tr('排序', 'Sort')}>
          <option value="relevance">{tr('按匹配度', 'Best match')}</option>
          <option value="recent">{tr('最新发表', 'Newest')}</option>
          <option value="impact">{tr('按影响力', 'Most cited')}</option>
          <option value="novelty">{tr('按新颖度', 'Most novel')}</option>
          <option value="title">{tr('按标题', 'Title')}</option>
        </select>
      </div>

      <div className="dr-list">
        {hitsQuery.isLoading ? (
          <LoadingState rows={4} />
        ) : hitsQuery.isError ? (
          <EmptyState
            compact
            icon="x"
            title={tr('无法加载检索结果', 'Couldn’t load the results')}
            desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
            action={<button className="btn btn-soft sm" onClick={() => void hitsQuery.refetch()}>{tr('重试', 'Retry')}</button>}
          />
        ) : !hits.length ? (
          <EmptyState
            compact
            icon="search"
            title={
              live
                ? tr('还在找，找到的论文会陆续列在这里', 'Still searching; papers appear here as they’re found')
                : query || filter
                  ? tr('没有匹配的论文', 'No matching papers')
                  : tr('这次没有找到论文', 'This search found no papers')
            }
          />
        ) : (
          hits.map((hit) => {
            const translation = translations.get(hit.id);
            return (
              <HitRow
                key={hit.id}
                hit={hit}
                checked={selected.has(hit.id)}
                expanded={expanded === hit.id}
                oa={oaByHit.get(hit.id)}
                translation={translation}
                translating={translation?.status === 'queued' || translation?.status === 'running' || (translateMutation.isPending && translateMutation.variables?.includes(hit.id) === true)}
                onToggle={() => toggleHit(hit.id)}
                onExpand={() => setExpanded((cur) => (cur === hit.id ? null : hit.id))}
                onTranslate={() => translateMutation.mutate([hit.id])}
              />
            );
          })
        )}
      </div>

      {pages > 1 && (
        <div className="dr-pages">
          <button className="btn btn-plain xs" disabled={page <= 1} onClick={() => setPage((v) => Math.max(1, v - 1))}>{tr('上一页', 'Previous')}</button>
          <span>{page} / {pages}</span>
          <button className="btn btn-plain xs" disabled={page >= pages} onClick={() => setPage((v) => v + 1)}>{tr('下一页', 'Next')}</button>
        </div>
      )}

      {/* 选了才出现：一条贴底的操作栏，加入文献库是唯一的主按钮 */}
      {selected.size > 0 && (
        <div className="dr-actions" role="region" aria-label={tr('对所选论文', 'For the selected papers')} data-testid="discover-actions">
          <span className="dr-actions-count">{tr(`已选 ${selected.size} 篇`, `${selected.size} selected`)}</span>
          <button
            className="btn btn-primary sm"
            disabled={!candidateIds.length || promoteMutation.isPending}
            title={!candidateIds.length ? tr('所选的都已在文献库里', 'All selected papers are already in the library') : undefined}
            onClick={() => promoteMutation.mutate(candidateIds)}
          >
            {promoteMutation.isPending
              ? tr('加入中…', 'Adding…')
              : tr(`加入文献库（${candidateIds.length}）`, `Add to library (${candidateIds.length})`)}
          </button>
          {/* 用不上的不摆：所选的没有开放 PDF 就没有「下载 PDF」 */}
          {pdfIds.length > 0 && (
            <button className="btn btn-ghost sm" disabled={cacheMutation.isPending} onClick={() => cacheMutation.mutate(pdfIds)}>
              {tr(`下载 PDF（${pdfIds.length}）`, `Download PDFs (${pdfIds.length})`)}
            </button>
          )}
          <button className="btn btn-plain sm" disabled={translateMutation.isPending} onClick={() => translateMutation.mutate(selectedHits.map((hit) => hit.id))}>
            {tr('译为中文', 'Translate to Chinese')}
          </button>
          {/* 桌面应用里批次到不了扩展（见 extensionDeliveryAvailable），不摆一个发不出去的按钮 */}
          {extensionDeliveryAvailable() && extensionHits.length > 0 && (
            <button
              className="btn btn-plain sm"
              disabled={extensionMutation.isPending}
              onClick={() => extensionMutation.mutate(extensionHits)}
            >
              {tr(`发送到浏览器扩展 · ${extensionHits.length}`, `Send to browser extension · ${extensionHits.length}`)}
            </button>
          )}
          <button type="button" className="btn btn-plain sm dr-actions-clear" onClick={() => setSelected(new Set())}>
            {tr('取消选择', 'Clear')}
          </button>
        </div>
      )}
    </div>
  );
}
