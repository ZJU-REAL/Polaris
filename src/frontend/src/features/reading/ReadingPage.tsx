import { useCallback, useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Icon } from '../../components/ui/Icon';
import '../shared/papers.css';
import './reader.css';
import { quoteProbe } from './evidenceText';
import { EmptyState } from '../../components/ui/EmptyState';
import { toast } from '../../components/ui/Toast';
import {
  api,
  ApiError,
  type HighlightCreateInput,
  type HighlightRead,
  type MyMeta,
  type PaperDetail,
  type ReadingStatus,
} from '../../lib/api';
import { tr } from '../../lib/i18n';
import { libraryPath, useTopicLibrary } from '../libraries/hooks';
import { usePoolConceptNav } from '../wiki/shared';
import { NotesPanel } from './NotesPanel';
import { HighlightsPanel } from './HighlightsPanel';
import { PdfReader, type JumpTarget } from './PdfReader';
import { ChatPanel } from './ChatPanel';
import { InfoPanel } from './InfoPanel';
import { READING_STATUS, readerBackLabel, type ReaderFrom } from './shared';

/* ============================================================
   /papers/:id/read — 论文阅读工作台：
   顶栏（返回 / 标题 / 星标 / 阅读状态）
   + 左：自建 PDF 阅读器（pdf.js，可划线）
   + 右：四面板（标注 / 笔记 / AI 伴读 / 论文信息）。
   划线与右侧标注列表共享选中态，可互相跳转。
   ============================================================ */

type PanelTab = 'highlights' | 'notes' | 'chat' | 'info';

// 右侧面板宽度约束（px）与存储键：拖拽调宽 / 收起状态持久化到 localStorage。
const RIGHT_MIN = 280;
const RIGHT_DEFAULT = 420;
const LEFT_MIN = 360; // 左侧阅读器至少保留的宽度，拖拽时据此算右侧上限
const LS_WIDTH = 'polaris.reading.rightWidth';
const LS_COLLAPSED = 'polaris.reading.rightCollapsed';

export function ReadingPage() {
  const { id = '' } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  // 上游来源（从相关研究 / 我的文献库 / 文献库进来时带上）：返回按钮据此回到真正的来处。
  const from = (location.state as { from?: ReaderFrom } | null)?.from ?? null;
  const [panel, setPanel] = useState<PanelTab>('highlights');
  const [activeHl, setActiveHl] = useState<string | null>(null);
  const [jump, setJump] = useState<JumpTarget | null>(null);
  const evidenceParams = new URLSearchParams(location.search);
  const evidenceLibraryId = evidenceParams.get('library_id');
  const evidenceAnchorId = evidenceParams.get('evidence');
  // ?quote=：想法里的文献依据只带原文，没有定位；PDF 读完后逐页找这段话
  const quoteParam = evidenceParams.get('quote');
  const evidenceQuery = useQuery({
    queryKey: ['library-evidence', evidenceLibraryId, id, evidenceAnchorId],
    queryFn: () => api.resolveLibraryEvidence(evidenceLibraryId!, id, evidenceAnchorId!),
    enabled: Boolean(id && evidenceLibraryId && evidenceAnchorId),
    retry: false,
  });

  const clearEvidenceLocation = useCallback(() => {
    const params = new URLSearchParams(location.search);
    params.delete('library_id');
    params.delete('evidence');
    params.delete('content_version_id');
    navigate(
      { pathname: location.pathname, search: params.size ? `?${params}` : '' },
      { replace: true },
    );
  }, [location.pathname, location.search, navigate]);

  useEffect(() => {
    const evidence = evidenceQuery.data;
    if (!evidence) return;
    if (evidence.status === 'paper' || !evidence.page_start) {
      setJump(null);
      clearEvidenceLocation();
      toast(
        tr(
          '找不到引用的原句，已打开论文开头。',
          'Couldn’t find the quoted sentence, so the paper opens at the start.',
        ),
        'info',
      );
      return;
    }
    setJump({
      id: evidence.anchor_id ?? evidenceAnchorId ?? evidence.chunk_id ?? 'evidence',
      page: evidence.page_start,
      nonce: performance.now(),
      rects: evidence.rects,
      quote: evidence.quoted_text,
      sectionPath: evidence.section_path,
    });
  }, [clearEvidenceLocation, evidenceAnchorId, evidenceQuery.data]);

  useEffect(() => {
    if (!evidenceQuery.isError) return;
    const error = evidenceQuery.error;
    if (!(error instanceof ApiError) || ![401, 403, 404].includes(error.status)) return;
    setJump(null);
    clearEvidenceLocation();
    toast(
      tr(
        '这条引用已失效，已打开论文开头。',
        'This citation is no longer available, so the paper opens at the start.',
      ),
      'info',
    );
  }, [clearEvidenceLocation, evidenceQuery.error, evidenceQuery.isError]);

  // 右侧面板：可拖拽宽度 + 可收起，均从 localStorage 恢复。
  const splitRef = useRef<HTMLDivElement>(null);
  const [rightWidth, setRightWidth] = useState<number>(() => {
    const v = Number(localStorage.getItem(LS_WIDTH));
    return v >= RIGHT_MIN ? v : RIGHT_DEFAULT;
  });
  // 窄窗口里 PDF 和侧栏一次只看一个（见 reader.css）；没记过偏好时先看 PDF
  const [rightCollapsed, setRightCollapsed] = useState<boolean>(() => {
    try {
      const v = localStorage.getItem(LS_COLLAPSED);
      if (v !== null) return v === '1';
    } catch {
      /* 读不到就按默认 */
    }
    return typeof window !== 'undefined' && window.innerWidth <= 1024;
  });
  useEffect(() => {
    localStorage.setItem(LS_WIDTH, String(Math.round(rightWidth)));
  }, [rightWidth]);
  useEffect(() => {
    localStorage.setItem(LS_COLLAPSED, rightCollapsed ? '1' : '0');
  }, [rightCollapsed]);

  // 拖拽分隔条调整右侧宽度：往左拖变宽，往右拖变窄；上限受左侧最小宽度约束。
  const onDragStart = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault();
      const startX = e.clientX;
      const startW = rightWidth;
      const container = splitRef.current;
      const onMove = (ev: MouseEvent) => {
        const maxW = container ? Math.max(RIGHT_MIN, container.clientWidth - LEFT_MIN) : 720;
        const next = Math.max(RIGHT_MIN, Math.min(startW - (ev.clientX - startX), maxW));
        setRightWidth(next);
      };
      const onUp = () => {
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
      };
      document.addEventListener('mousemove', onMove);
      document.addEventListener('mouseup', onUp);
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';
    },
    [rightWidth],
  );

  const paperQuery = useQuery({
    queryKey: ['paper', id],
    queryFn: () => api.getPaper(id),
    enabled: !!id,
    retry: false,
  });
  const paper = paperQuery.data;

  const highlightsQuery = useQuery({
    queryKey: ['paper-highlights', id],
    queryFn: () => api.listPaperHighlights(id),
    enabled: !!id,
    retry: false,
  });
  const highlights = highlightsQuery.data ?? [];

  // —— 我的文献库：打开阅读页成功拿到论文后上报一次浏览（失败静默） ——
  const visitedRef = useRef<string | null>(null);
  const paperId = paperQuery.data?.id;
  useEffect(() => {
    if (!paperId || visitedRef.current === paperId) return;
    visitedRef.current = paperId;
    api
      .recordLibraryVisit(paperId)
      .then(() => {
        void queryClient.invalidateQueries({ queryKey: ['library-state', paperId] });
        void queryClient.invalidateQueries({ queryKey: ['library'] });
      })
      .catch(() => {
        /* 浏览埋点失败不打扰阅读 */
      });
  }, [paperId, queryClient]);

  // —— 我的文献库：收藏状态 + 书签 toggle ——
  const libStateQuery = useQuery({
    queryKey: ['library-state', id],
    queryFn: () => api.getLibraryState(id),
    enabled: !!id,
    retry: false,
  });
  const libState = libStateQuery.data;
  const libSaveMutation = useMutation({
    mutationFn: () =>
      libState?.saved && libState.entry_id
        ? api.removeLibraryEntry(libState.entry_id, 'unsave')
        : api.saveToLibrary({ paper_id: id }).then(() => undefined),
    onSuccess: () => {
      toast(
        libState?.saved
          ? tr('已移入回收站', 'Moved to trash')
          : tr('已收藏到我的文献库', 'Saved to My library'),
        'ok',
      );
      void queryClient.invalidateQueries({ queryKey: ['library-state', id] });
      void queryClient.invalidateQueries({ queryKey: ['library'] });
    },
    onError: (e) =>
      toast(`${tr('操作失败：', 'Something went wrong: ')}${e instanceof Error ? e.message : String(e)}`, 'error'),
  });

  // —— 课题「相关研究」书架：入架状态 + 加入/移出（P5a） ——
  const projectId = paper?.project_id;
  const shelfIdsQuery = useQuery({
    queryKey: ['shelf-ids', projectId],
    queryFn: () => api.listShelfIds(projectId!),
    enabled: !!projectId,
    retry: false,
  });
  const shelved = !!paperId && (shelfIdsQuery.data?.paper_ids ?? []).includes(paperId);
  const shelfMutation = useMutation({
    mutationFn: () =>
      shelved
        ? api.removeFromShelf(projectId!, paperId!)
        : api.addToShelf(projectId!, { paper_id: paperId! }).then(() => undefined),
    onSuccess: () => {
      toast(
        shelved
          ? tr('已从相关研究移除，我的文献库中仍保留', 'Removed from related work. It stays in My library.')
          : tr('已加入相关研究', 'Added to related work'),
        'ok',
      );
      void queryClient.invalidateQueries({ queryKey: ['shelf-ids', projectId] });
      void queryClient.invalidateQueries({ queryKey: ['shelf', projectId] });
      // 入架同步收藏进个人库
      void queryClient.invalidateQueries({ queryKey: ['library-state', id] });
      void queryClient.invalidateQueries({ queryKey: ['library'] });
    },
    onError: (e) =>
      toast(`${tr('操作失败：', 'Something went wrong: ')}${e instanceof Error ? e.message : String(e)}`, 'error'),
  });

  const invalidateHighlights = useCallback(
    () => void queryClient.invalidateQueries({ queryKey: ['paper-highlights', id] }),
    [queryClient, id],
  );

  const createHlMutation = useMutation({
    mutationFn: (input: HighlightCreateInput) => api.createPaperHighlight(id, input),
    onSuccess: (created) => {
      setActiveHl(created.id);
      setPanel('highlights');
      invalidateHighlights();
    },
    onError: (e) => toast(`${tr('划线失败：', 'Couldn’t highlight: ')}${e instanceof Error ? e.message : String(e)}`, 'error'),
  });

  // 星标 / 阅读状态（乐观更新详情缓存，列表页缓存失效）
  const metaMutation = useMutation({
    mutationFn: (input: Partial<MyMeta>) => api.putMyMeta(id, input),
    onSuccess: (meta) => {
      queryClient.setQueryData<PaperDetail>(['paper', id], (old) =>
        old ? { ...old, starred: meta.starred, reading_status: meta.reading_status } : old,
      );
      if (paper) void queryClient.invalidateQueries({ queryKey: ['papers', paper.project_id] });
    },
    onError: (e) => toast(`${tr('更新失败：', 'Couldn’t update: ')}${e instanceof Error ? e.message : String(e)}`, 'error'),
  });

  // 论文所属文献库：「回文献库」这类跳转的落点。后端直接给 library_id；旧后端没这个字段时
  // 退回「按起源课题反查库」（库与课题解耦后 project_id 会清空，届时只剩库列表兜底）。
  const topicLib = useTopicLibrary(paper?.library_id ? null : paper?.project_id ?? null);
  const paperLibId = paper?.library_id ?? topicLib?.id ?? null;
  const libHref = (suffix: string) => (paperLibId ? libraryPath(paperLibId, suffix) : '/libraries');
  // 阅读页按论文 id 取数、与课题无关，是池级上下文：概念一律进不限库的概念页
  const { openConcept, openConceptByName } = usePoolConceptNav();

  // 没有 PDF 时没法划线：先给论文信息（要点和解读），别停在一个只能说「还没有划线」的面板上
  const paperIdLoaded = paper?.id;
  const noPdf = paper ? !paper.pdf_available : false;
  useEffect(() => {
    if (paperIdLoaded && noPdf) setPanel((p) => (p === 'highlights' ? 'info' : p));
  }, [paperIdLoaded, noPdf]);

  const onQuoteLocated = useCallback(
    (page: number | null) => {
      if (!quoteParam) return;
      if (page) {
        setJump({ id: 'quote', page, nonce: performance.now(), quote: quoteProbe(quoteParam) });
      } else {
        toast(tr('没在 PDF 里找到这段原文，已打开论文开头', 'Couldn’t find that passage in the PDF, so the paper opens at the start'), 'info');
      }
    },
    [quoteParam],
  );

  const onHighlightClick = useCallback((hlId: string) => {
    setActiveHl(hlId);
    setPanel('highlights');
  }, []);

  const onJump = useCallback((h: HighlightRead) => {
    setActiveHl(h.id);
    setJump({ id: h.id, page: h.page, nonce: performance.now() });
  }, []);

  if (paperQuery.isLoading) {
    return <div className="empty" style={{ marginTop: 120 }}>{tr('加载中…', 'Loading…')}</div>;
  }
  if (paperQuery.isError || !paper) {
    return (
      <div style={{ marginTop: 100 }}>
        <EmptyState
          icon="x"
          title={tr('无法打开这篇论文', 'Couldn’t open this paper')}
          desc={tr('论文可能已被删除，或本机引擎未运行。', 'The paper may have been deleted, or the local engine isn’t running.')}
          action={
            <button className="btn btn-ghost" onClick={() => navigate(from ? from.href : '/libraries')}>
              <Icon name="book" size={14} />
              {from ? readerBackLabel(from.kind) : tr('回文献库', 'Back to libraries')}
            </button>
          }
        />
      </div>
    );
  }

  const starred = paper.starred ?? false;
  const readingStatus: ReadingStatus = paper.reading_status ?? 'unread';
  const libSaved = libState?.saved ?? false;
  const evidenceTemporarilyUnavailable = Boolean(
    evidenceAnchorId
    && evidenceQuery.isError
    && (!(evidenceQuery.error instanceof ApiError) || evidenceQuery.error.status >= 500),
  );

  return (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column', padding: '14px 18px 16px' }}>
      {/* —— 顶栏：一行。返回 · 标题（截断）· 收进相关研究 / 收藏 / 星标 · 阅读状态 · 侧栏
          窄屏（主区 ≤ 900px）返回只留箭头，阅读状态换成一个小下拉，整行不换行 —— */}
      <div className="rd-head" data-testid="reader-head">
        <button
          className="btn btn-plain sm rd-back"
          title={from ? readerBackLabel(from.kind) : tr('回文献库', 'Back to library')}
          onClick={() => navigate(from ? from.href : libHref(`?paper=${paper.id}`))}
        >
          <Icon name="chevron" size={13} style={{ transform: 'rotate(180deg)' }} />
          <span className="rd-back-label">{from ? readerBackLabel(from.kind) : tr('回文献库', 'Back to library')}</span>
        </button>
        <div className="rd-title-wrap">
          <div className="rd-title" title={paper.title}>
            {paper.title}
          </div>
          <div className="rd-kicker">
            {[paper.year, paper.arxiv_id ? `arXiv ${paper.arxiv_id}` : paper.venue].filter(Boolean).join(' · ') || tr('论文', 'Paper')}
          </div>
        </div>
        <div className="rd-actions">
          <button
            className="icon-btn"
            title={
              shelved
                ? tr('从相关研究移除', 'Remove from related work')
                : tr('加入相关研究', 'Add to related work')
            }
            aria-pressed={shelved}
            disabled={shelfMutation.isPending || shelfIdsQuery.isLoading}
            onClick={() => shelfMutation.mutate()}
            style={{ color: shelved ? 'var(--accent)' : 'var(--text-3)' }}
          >
            <Icon name="pin" size={16} />
          </button>
          <button
            className="icon-btn"
            title={
              libSaved
                ? tr('取消收藏（移入回收站）', 'Unsave (moves to trash)')
                : tr('收藏到我的文献库', 'Save to My library')
            }
            aria-pressed={libSaved}
            disabled={libSaveMutation.isPending || libStateQuery.isLoading}
            onClick={() => libSaveMutation.mutate()}
            style={{ color: libSaved ? 'var(--accent)' : 'var(--text-3)' }}
          >
            <Icon name={libSaved ? 'bookmarkFill' : 'bookmark'} size={16} />
          </button>
          <button
            className="icon-btn"
            title={starred ? tr('取消星标', 'Unstar') : tr('加星标', 'Star')}
            aria-pressed={starred}
            disabled={metaMutation.isPending}
            onClick={() => metaMutation.mutate({ starred: !starred })}
            style={{ color: starred ? 'var(--warn-tx)' : 'var(--text-3)' }}
            data-testid="reader-star"
          >
            <Icon name={starred ? 'starFill' : 'star'} size={16} />
          </button>
          {/* 阅读状态：宽时三个安静的选项，窄时一个下拉（同一份状态） */}
          <div className="rd-state-tabs" role="radiogroup" aria-label={tr('阅读状态', 'Reading status')}>
            {READING_STATUS.map((m) => (
              <button
                key={m.v}
                type="button"
                role="radio"
                aria-checked={readingStatus === m.v}
                className={'pl-qtab' + (readingStatus === m.v ? ' is-on' : '')}
                disabled={metaMutation.isPending}
                onClick={() => metaMutation.mutate({ reading_status: m.v })}
              >
                {tr(m.label, m.en)}
              </button>
            ))}
          </div>
          <select
            className="pl-sort rd-state-select"
            aria-label={tr('阅读状态', 'Reading status')}
            value={readingStatus}
            disabled={metaMutation.isPending}
            onChange={(e) => metaMutation.mutate({ reading_status: e.target.value as ReadingStatus })}
            data-testid="reader-state-select"
          >
            {READING_STATUS.map((m) => (
              <option key={m.v} value={m.v}>
                {tr(m.label, m.en)}
              </option>
            ))}
          </select>
          <button
            className="icon-btn"
            title={rightCollapsed ? tr('展开侧栏', 'Expand panel') : tr('收起侧栏', 'Collapse panel')}
            aria-pressed={!rightCollapsed}
            onClick={() => setRightCollapsed((c) => !c)}
            style={{ color: rightCollapsed ? 'var(--text-3)' : 'var(--accent)' }}
          >
            <Icon name="sidebar" size={16} />
          </button>
        </div>
      </div>

      {evidenceTemporarilyUnavailable && (
        <div className="row gap8 wrap" style={{ flexShrink: 0, marginBottom: 10, padding: '8px 10px', border: '1px solid var(--warn-bd)', background: 'var(--warn-bg)', color: 'var(--warn-tx)' }}>
          <Icon name="link" size={14} />
          <span style={{ flex: 1, fontSize: 12 }}>
            {tr('暂时无法定位引用的原句。', 'Couldn’t locate the quoted sentence right now.')}
          </span>
          <button className="btn btn-ghost sm" disabled={evidenceQuery.isFetching} onClick={() => void evidenceQuery.refetch()}>
            <Icon name="refresh" size={12} style={evidenceQuery.isFetching ? { animation: 'spin 1s linear infinite' } : undefined} />
            {tr('重试', 'Retry')}
          </button>
        </div>
      )}

      {/* —— 左右分栏：右侧可拖拽调宽 / 收起 ——
          外层 .workbench-panx 只在手机上发力：分栏最小可用宽约 640px，窄屏
          放不下，整体改横向平移而不是撑破外壳（拖拽仍是鼠标事件，触屏无效，
          待后续批次补手势）。 */}
      <div className="workbench-panx" style={{ flex: 1, minHeight: 0 }}>
        <div ref={splitRef} className="workbench-panx-inner reader-split" style={{ height: '100%', display: 'flex' }}>
          {/* 左：PDF 阅读器（可划线） */}
          <div
            className="card reader-pdf"
            style={{ flex: 1, minWidth: 0, minHeight: 0, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}
          >
            <PdfReader
              paper={paper}
              libraryId={evidenceLibraryId ?? paperLibId}
              highlights={highlights}
              activeHighlightId={activeHl}
              creating={createHlMutation.isPending}
              onCreateHighlight={(input) => createHlMutation.mutate(input)}
              onHighlightClick={onHighlightClick}
              jumpTarget={jump}
              quoteSearch={quoteParam}
              onQuoteLocated={onQuoteLocated}
            />
          </div>

          {!rightCollapsed && (
            <>
              {/* 拖拽分隔条：拖动调宽，双击复位 */}
              <div
                className="reader-drag"
                onMouseDown={onDragStart}
                onDoubleClick={() => setRightWidth(RIGHT_DEFAULT)}
                title={tr('拖动调整宽度，双击还原', 'Drag to resize. Double-click to reset.')}
                style={{
                  width: 12,
                  flexShrink: 0,
                  cursor: 'col-resize',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                }}
              >
                <div style={{ width: 3, height: 42, borderRadius: 3, background: 'var(--border-2)' }} />
              </div>

              {/* 右：四面板 */}
              <div
                className="card reader-side"
                style={{ width: rightWidth, maxWidth: '50%', flexShrink: 0, minWidth: 0, minHeight: 0, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}
              >
                <div className="scroll" style={{ padding: '8px 12px', flexShrink: 0, overflowX: 'auto', borderBottom: '0.5px solid var(--border)' }}>
                  {/* 安静的文字页签，和文献库页的子视图切换一样；窄面板里放不下就横向滚动 */}
                  <div className="pl-quiet-tabs" role="tablist" style={{ width: 'max-content' }}>
                    {(
                      [
                        { v: 'highlights', label: `${tr('划线', 'Highlights')}${highlights.length ? ` ${highlights.length}` : ''}` },
                        { v: 'notes', label: `${tr('笔记', 'Notes')}${paper.note_count ? ` ${paper.note_count}` : ''}` },
                        { v: 'chat', label: tr('问 AI', 'Ask AI') },
                        { v: 'info', label: tr('论文信息', 'Paper info') },
                      ] as { v: PanelTab; label: string }[]
                    ).map((t) => (
                      <button
                        key={t.v}
                        type="button"
                        role="tab"
                        aria-selected={panel === t.v}
                        className={'pl-qtab' + (panel === t.v ? ' is-on' : '')}
                        data-testid={`reader-tab-${t.v}`}
                        onClick={() => setPanel(t.v)}
                      >
                        {t.label}
                      </button>
                    ))}
                  </div>
            </div>
            {panel === 'highlights' ? (
              <HighlightsPanel
                paperId={paper.id}
                pid={paper.project_id ?? ''}
                highlights={highlights}
                loading={highlightsQuery.isLoading}
                error={highlightsQuery.isError}
                activeHighlightId={activeHl}
                onJump={onJump}
                onChanged={invalidateHighlights}
              />
            ) : panel === 'notes' ? (
              <NotesPanel paperId={paper.id} pid={paper.project_id ?? ''} />
            ) : panel === 'chat' ? (
              <ChatPanel paperId={paper.id} pid={paper.project_id ?? ''} />
            ) : (
              <InfoPanel paper={paper} onWikiLink={openConceptByName} onOpenConcept={openConcept} />
            )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
