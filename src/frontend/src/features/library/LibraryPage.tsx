import { useCallback, useEffect, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Icon } from '../../components/ui/Icon';
import { DotsMenu } from '../../components/ui/DotsMenu';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { ConfirmModal } from '../../components/ui/ConfirmModal';
import { citationExportItems, ExportDropdown } from '../../components/ui/ExportDropdown';
import { toast } from '../../components/ui/Toast';
import {
  api,
  type CitationFormat,
  type LibraryEntry,
  type LibrarySort,
  type LibraryTab,
  type Publication,
  type ReadingStatus,
} from '../../lib/api';
import { fmtRelative } from '../../lib/format';
import { tr } from '../../lib/i18n';
import { PaperRow, shortAuthors } from '../shared/PaperRow';
import '../libraries/papersHome.css';
import '../../app/DirectionNav.css';
import '../wiki/workbench.css';
import {
  AdvancedPanel,
  AdvancedToggle,
  FilterInput,
  MyTagField,
  parseYear,
  ReadingStatusField,
  SearchInput,
  SemanticSwitch,
  saveBlob,
  useDebounced,
  YearRangeField,
} from '../wiki/shared';
import { PublicationsTab, PUBLICATIONS_PAGE_SIZE } from './PublicationsTab';
import { PersonalChatTab } from './PersonalChatTab';
import { DailyLikedTab } from './DailyLikedTab';
import { AuthorBindWizard } from './AuthorBindWizard';
import { AddToLibraryModal } from './AddToLibraryModal';
import { TrashModal, type TrashItemView } from '../shared/TrashModal';
import { entrySnapshot, LibraryDetailPane, pubSnapshot } from './LibraryDetailPane';

/* ============================================================
   /library — 我的文献库。和文献库页同一个骨架：页头（标题、一行数量、
   添加论文 + ⋯）+ 下划线页签（收藏 / 最近读过 / 来自每日新论文 / 问答 /
   我发表的，?tab= 记在地址里），下面一张卡：左边列表，右边详情；
   窄屏一次只看一边。回收站和清空记录在 ⋯ 里。
   我发表的未填署名信息时表单占满整卡，填好后同样双栏。
   ============================================================ */

const PAGE_SIZE = 20;
// 语义检索一次返回一组结果（不分页），上限比普通分页大些
const SEMANTIC_SIZE = 50;
// 回收站弹窗一次拉这么多条（不分页，超出的在弹窗里提示总数）
const TRASH_SIZE = 100;

/** 页面级 tab：收藏 / 最近读过（同一套列表端点）+ 来自每日新论文 + 问答 + 我发表的。 */
type PageTab = 'saved' | 'history' | 'liked' | 'publications' | 'chat';
const PAGE_TABS: readonly PageTab[] = ['saved', 'history', 'liked', 'chat', 'publications'];

/** 地址里的 ?tab= → 页签；认不出的落到收藏。 */
export function readMineTab(raw: string | null): PageTab {
  return (PAGE_TABS as readonly string[]).includes(raw ?? '') ? (raw as PageTab) : 'saved';
}
/** 列表 tab：收藏 / 浏览记录（走同一套列表端点）。 */
type ListTab = Extract<LibraryTab, 'saved' | 'history'>;

// 模块级常量不调 tr()：保留 zh/en 字段，渲染处再 tr
const SORTS: { v: LibrarySort; zh: string; en: string }[] = [
  { v: 'recent', zh: '按最近浏览', en: 'By recency' },
  { v: 'title', zh: '按标题', en: 'By title' },
  { v: 'visits', zh: '按次数', en: 'By visits' },
  { v: 'year', zh: '按年份', en: 'By year' },
];

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/* ---------------- 列表行（同文献追踪 PaperRow 版式 + active 选中态） ---------------- */

function EntryRow({
  entry,
  tab,
  active,
  busy,
  selectMode,
  checked,
  onToggleCheck,
  onSelect,
  onToggleSave,
  onPurge,
}: {
  entry: LibraryEntry;
  tab: ListTab;
  active: boolean;
  busy: boolean;
  selectMode: boolean;
  checked: boolean;
  onToggleCheck: () => void;
  onSelect: () => void;
  onToggleSave: () => void;
  onPurge: () => void;
}) {
  // 和文献库里的论文行同一个样子（features/shared/PaperRow）：标题、作者 · 年 · 期刊 · 看过几次、一句话
  return (
    <PaperRow
      title={entry.title}
      meta={[
        shortAuthors(entry.authors),
        entry.year,
        entry.venue && !/^[a-z-]+(\.[A-Za-z-]{2,})?$/.test(entry.venue) ? entry.venue : null,
        entry.visit_count > 0
          ? tr(`${fmtRelative(entry.last_visited_at)}看过`, `viewed ${fmtRelative(entry.last_visited_at)}`)
          : null,
        entry.last_paper_id === null ? tr('原文所在的课题已删除', 'its topic was deleted') : null,
      ]}
      summary={entry.tldr ?? entry.abstract}
      active={active}
      onClick={onSelect}
      leading={
        selectMode ? (
          <input
            type="checkbox"
            checked={checked}
            disabled={entry.last_paper_id === null}
            aria-label={tr('选择这篇论文', 'Select this paper')}
            onClick={(e) => e.stopPropagation()}
            onChange={onToggleCheck}
            title={
              entry.last_paper_id === null
                ? tr('原文已删除，无法导出引用', 'The paper was deleted, so its citation can’t be exported')
                : undefined
            }
          />
        ) : undefined
      }
      trailing={
        <>
          <button
            className="icon-btn"
            disabled={busy}
            title={entry.saved ? tr('取消收藏（移入回收站）', 'Unsave (moves to trash)') : tr('收藏', 'Save')}
            aria-label={entry.saved ? tr('取消收藏', 'Unsave') : tr('收藏', 'Save')}
            style={{ color: entry.saved ? 'var(--accent)' : 'var(--text-3)', width: 26, height: 26 }}
            onClick={onToggleSave}
          >
            <Icon name={entry.saved ? 'bookmarkFill' : 'bookmark'} size={14} />
          </button>
          {tab === 'history' && (
            <button
              className="icon-btn"
              disabled={busy}
              title={tr('删除这条记录', 'Delete this entry')}
              aria-label={tr('删除这条记录', 'Delete this entry')}
              style={{ color: 'var(--text-3)', width: 26, height: 26 }}
              onClick={onPurge}
            >
              <Icon name="trash" size={14} />
            </button>
          )}
        </>
      }
    />
  );
}

/** 右栏未选中时的轻量空态。 */
function PickHint() {
  return (
    <div className="empty" style={{ margin: 'auto' }}>
      {tr('选择一篇论文查看详情', 'Select a paper to see details')}
    </div>
  );
}

/* ---------------- 回收站 ---------------- */

/** 我的文献库回收站：弹窗外壳复用共享 TrashModal，端点与行映射留在这里。
    取消收藏是软删，条目落在这里，可召回或彻底删除；浏览记录不受影响。 */
function PersonalTrashModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const queryClient = useQueryClient();

  const trashQuery = useQuery({
    queryKey: ['library', 'trash', TRASH_SIZE],
    queryFn: () => api.listLibrary({ tab: 'trash', sort: 'recent', page: 1, size: TRASH_SIZE }),
    enabled: open,
    retry: false,
  });
  const trashed = useMemo(() => trashQuery.data?.items ?? [], [trashQuery.data]);

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['library'] });
    void queryClient.invalidateQueries({ queryKey: ['library-state'] });
  };

  const restoreMutation = useMutation({
    mutationFn: (entryId: string) => api.restoreLibraryEntry(entryId),
    onSuccess: (entry) => {
      toast(`${tr('已恢复：', 'Restored: ')}${entry.title.slice(0, 30)}`, 'ok');
      invalidate();
    },
    onError: (e) => toast(`${tr('恢复失败：', 'Couldn’t restore: ')}${errText(e)}`, 'error'),
  });

  const purgeMutation = useMutation({
    mutationFn: (entryId: string) => api.removeLibraryEntry(entryId, 'purge'),
    onSuccess: () => {
      toast(tr('已永久删除', 'Deleted permanently'), 'ok');
      invalidate();
    },
    onError: (e) => toast(`${tr('删除失败：', 'Couldn’t delete: ')}${errText(e)}`, 'error'),
  });

  const emptyMutation = useMutation({
    mutationFn: () => api.emptyPersonalTrash(),
    onSuccess: (res) => {
      toast(tr(`已清空回收站，共 ${res.deleted} 条`, `Emptied trash (${res.deleted} ${res.deleted === 1 ? 'entry' : 'entries'})`), 'ok');
      invalidate();
    },
    onError: (e) => toast(`${tr('清空失败：', 'Couldn’t empty the trash: ')}${errText(e)}`, 'error'),
  });

  const items = useMemo<TrashItemView[]>(
    () =>
      trashed.map((entry) => {
        const authors = entry.authors.map((a) => a.name).join(', ');
        return {
          id: entry.id,
          code: entry.arxiv_id ?? entry.venue ?? '—',
          year: entry.year,
          title: entry.title,
          leading:
            entry.last_paper_id === null ? (
              <span style={{ fontSize: 11, color: 'var(--text-3)' }}>
                {tr('来源课题已删除', 'Topic deleted')}
              </span>
            ) : undefined,
          aside: (
            <span className="mono" style={{ fontSize: 11, color: 'var(--text-3)' }}>
              {tr(`${fmtRelative(entry.trashed_at)} 删除`, `Deleted ${fmtRelative(entry.trashed_at)}`)}
            </span>
          ),
          desc: entry.tldr ?? entry.abstract ?? (authors || null),
          searchText: [entry.title, authors].join('\n'),
        };
      }),
    [trashed],
  );

  return (
    <TrashModal
      open={open}
      onClose={onClose}
      sub={tr(
        '取消收藏的论文会放在这里。',
        'Papers you unsave appear here.',
      )}
      items={items}
      total={trashQuery.data?.total}
      loading={trashQuery.isLoading}
      busy={restoreMutation.isPending || purgeMutation.isPending || emptyMutation.isPending}
      emptying={emptyMutation.isPending}
      onRestore={(id) => restoreMutation.mutate(id)}
      onPurge={(id) => purgeMutation.mutate(id)}
      onEmpty={() => emptyMutation.mutate()}
      emptyWarning={(n) =>
        tr(
          `回收站中的 ${n} 条记录将被永久删除，且无法恢复。`,
          `All ${n} ${n === 1 ? 'entry' : 'entries'} in the trash will be deleted permanently.`,
        )
      }
      restoreHint={tr('恢复到我的收藏', 'Restore to Saved')}
      purgeHint={tr('永久删除', 'Delete permanently')}
    />
  );
}

export function LibraryPage() {
  const queryClient = useQueryClient();

  // 页签记在地址里（论文首页的「最近读过」直接链到 ?tab=history）
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = readMineTab(searchParams.get('tab'));
  const setTab = useCallback(
    (t: PageTab) =>
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (t === 'saved') next.delete('tab');
          else next.set('tab', t);
          return next;
        },
        { replace: false },
      ),
    [setSearchParams],
  );
  const [qInput, setQInput] = useState('');
  const q = useDebounced(qInput.trim());
  // 语义检索开关（true=按意思检索；只有「我的收藏」支持）
  const [semanticOn, setSemanticOn] = useState(false);
  const [sort, setSort] = useState<LibrarySort>('recent');
  const [page, setPage] = useState(1);
  const [clearOpen, setClearOpen] = useState(false);
  const [trashOpen, setTrashOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);

  // 多选（批量删除 / 导出引用）：默认关闭，仅「我的收藏」可用。
  // 选中集合是「条目 id → 论文 id」的映射：删除按条目 id 走个人库端点，
  // 导出按论文 id 走引用端点；勾选时就记下映射，跨页/跨搜索都能带着走。
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Map<string, string>>(new Map());

  // 高级检索：年份区间 / 作者 / 机构 / 期刊会议 / 我的标签 / 阅读状态 / 星标（走后端）
  const [advOpen, setAdvOpen] = useState(false);
  const [author, setAuthor] = useState('');
  const [affiliation, setAffiliation] = useState('');
  const [venue, setVenue] = useState('');
  const [yearFrom, setYearFrom] = useState('');
  const [yearTo, setYearTo] = useState('');
  const [myTag, setMyTag] = useState('');
  const [readingStatus, setReadingStatus] = useState<'' | ReadingStatus>('');
  const [starred, setStarred] = useState(false);

  const advActive =
    !!author.trim() ||
    !!affiliation.trim() ||
    !!venue.trim() ||
    !!yearFrom.trim() ||
    !!yearTo.trim() ||
    !!myTag ||
    readingStatus !== '' ||
    starred;
  const clearAdvanced = () => {
    setAuthor('');
    setAffiliation('');
    setVenue('');
    setYearFrom('');
    setYearTo('');
    setMyTag('');
    setReadingStatus('');
    setStarred(false);
  };

  // 点作者/机构 → 列表只留匹配的条目（走已有的高级检索），其余条件重置并展开面板
  const applyAdvFilter = useCallback((patch: { author?: string; affiliation?: string }) => {
    setSemanticOn(false);
    setQInput('');
    setAuthor(patch.author ?? '');
    setAffiliation(patch.affiliation ?? '');
    setVenue('');
    setYearFrom('');
    setYearTo('');
    setMyTag('');
    setReadingStatus('');
    setStarred(false);
    setAdvOpen(true);
    if (patch.author) {
      toast(tr(`已筛选作者：${patch.author}`, `Filtered by author: ${patch.author}`), 'info');
    } else if (patch.affiliation) {
      toast(tr(`已筛选机构：${patch.affiliation}`, `Filtered by affiliation: ${patch.affiliation}`), 'info');
    }
  }, []);
  const filterByAuthor = useCallback((name: string) => applyAdvFilter({ author: name }), [applyAdvFilter]);
  const filterByAffiliation = useCallback(
    (name: string) => applyAdvFilter({ affiliation: name }),
    [applyAdvFilter],
  );

  // 双栏选中态：收藏/记录共用一份（同一种条目），「我发表的」单独一份。
  // 翻页/搜索/切 tab 都不清空——右栏基于选中时的快照继续展示，
  // 当前页里若还有同 id 条目则换用最新数据。
  const [selEntry, setSelEntry] = useState<LibraryEntry | null>(null);
  const [selPub, setSelPub] = useState<Publication | null>(null);
  // 「我发表的」：修改署名信息时整卡显示表单
  const [editingAuthor, setEditingAuthor] = useState(false);

  // 语义检索：仅「我的收藏」+ 有关键词时生效（浏览记录是流水，不做语义）；
  // 语义态不分页、高级过滤置灰（后端按向量相似度返回一组结果）
  const semantic = tab === 'saved' && semanticOn && !!q;

  // tab / 搜索词 / 检索模式 / 排序 / 高级条件变化时回到第一页
  useEffect(() => {
    setPage(1);
  }, [tab, q, semanticOn, sort, author, affiliation, venue, yearFrom, yearTo, myTag, readingStatus, starred]);

  // 切 tab / 换搜索词 / 换检索模式时清空多选（避免选中集跨上下文残留）
  useEffect(() => {
    setSelected(new Map());
    setSelectMode(false);
  }, [tab, q, semanticOn]);

  const onLibraryTab = tab === 'saved' || tab === 'history';
  const listQuery = useQuery({
    queryKey: [
      'library', tab, q, semantic, sort, page,
      author.trim(), affiliation.trim(), venue.trim(), yearFrom.trim(), yearTo.trim(),
      myTag, readingStatus, starred,
    ],
    queryFn: () =>
      api.listLibrary({
        tab: tab as ListTab,
        q: q || undefined,
        mode: semantic ? 'semantic' : undefined,
        sort,
        page: semantic ? 1 : page,
        size: semantic ? SEMANTIC_SIZE : PAGE_SIZE,
        // 语义态不叠加高级过滤（后端语义分支忽略），关键词态照常带上
        author: semantic ? undefined : author.trim() || undefined,
        affiliation: semantic ? undefined : affiliation.trim() || undefined,
        venue: semantic ? undefined : venue.trim() || undefined,
        year_from: semantic ? undefined : parseYear(yearFrom),
        year_to: semantic ? undefined : parseYear(yearTo),
        my_tag: semantic ? undefined : myTag || undefined,
        reading_status: semantic ? undefined : readingStatus || undefined,
        starred: semantic ? undefined : starred || undefined,
      }),
    enabled: onLibraryTab,
    retry: false,
    placeholderData: keepPreviousData,
  });

  // 页签上的数量：收藏 / 最近读过各拉一条，只要 total（['library'] 前缀一失效就跟着刷新）
  const savedCountQuery = useQuery({
    queryKey: ['library', 'count', 'saved'],
    queryFn: () => api.listLibrary({ tab: 'saved', sort: 'recent', page: 1, size: 1 }),
    retry: false,
  });
  const historyCountQuery = useQuery({
    queryKey: ['library', 'count', 'history'],
    queryFn: () => api.listLibrary({ tab: 'history', sort: 'recent', page: 1, size: 1 }),
    retry: false,
  });
  const savedTotal = savedCountQuery.data?.total;
  const historyTotal = historyCountQuery.data?.total;

  // 「我发表的」待确认数：给 tab 标签上的数量徽标用（与 PublicationsTab 内的
  // pending 列表共用同一个 queryKey，切进去时直接复用缓存）
  const pendingBadgeQuery = useQuery({
    queryKey: ['publications', 'pending', 1],
    queryFn: () => api.listPublications({ status: 'pending', page: 1, size: PUBLICATIONS_PAGE_SIZE }),
    retry: false,
  });
  const pendingCount = pendingBadgeQuery.data?.counts.pending ?? 0;

  // 「我发表的」署名信息（与 PublicationsTab 原查询同 key，缓存互通）：
  // 未填 → 表单占满整卡；已填 → 双栏
  const profileQuery = useQuery({
    queryKey: ['author-profile'],
    queryFn: () => api.getAuthorProfile(),
    enabled: tab === 'publications',
    retry: false,
  });
  const profile = profileQuery.data ?? null;

  const data = listQuery.data;
  const entries = data?.items ?? [];
  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.size)) : 1;

  // 选中条目若还在当前页，用列表里的最新数据（收藏态等会实时变化）
  const shownEntry = selEntry ? (entries.find((e) => e.id === selEntry.id) ?? selEntry) : null;

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['library'] });
    // 阅读页书签按钮共享的状态缓存也一并失效
    void queryClient.invalidateQueries({ queryKey: ['library-state'] });
  };

  // 取消收藏 = 软删：条目进回收站，可召回（不是永久删掉）
  const toggleMutation = useMutation({
    mutationFn: (entry: LibraryEntry) =>
      entry.saved
        ? api.removeLibraryEntry(entry.id, 'unsave')
        : api.saveToLibrary({ entry_id: entry.id }).then(() => undefined),
    onSuccess: (_d, entry) => {
      toast(
        entry.saved ? tr('已移入回收站', 'Moved to trash') : tr('已收藏', 'Saved'),
        'ok',
      );
      // 选中的就是这条时同步右栏快照里的收藏态
      setSelEntry((old) => (old && old.id === entry.id ? { ...old, saved: !entry.saved } : old));
      invalidate();
    },
    onError: (e) => toast(`${tr('操作失败：', 'Something went wrong: ')}${errText(e)}`, 'error'),
  });

  // 浏览记录里的「彻底删除这条记录」（收藏条目的软删走上面的 toggleMutation）
  const purgeMutation = useMutation({
    mutationFn: (entry: LibraryEntry) => api.removeLibraryEntry(entry.id, 'purge'),
    onSuccess: (_d, entry) => {
      toast(tr('已删除', 'Deleted'), 'ok');
      // 删除的是当前选中项 → 清空右栏
      setSelEntry((old) => (old && old.id === entry.id ? null : old));
      invalidate();
    },
    onError: (e) => toast(`${tr('删除失败：', 'Couldn’t delete: ')}${errText(e)}`, 'error'),
  });

  // 多选批量取消收藏：后端没有批量端点，按选中集逐条调（同样是软删，落回收站）
  const bulkUnsaveMutation = useMutation({
    mutationFn: async (entryIds: string[]) => {
      await Promise.all(entryIds.map((id) => api.removeLibraryEntry(id, 'unsave')));
      return entryIds.length;
    },
    onSuccess: (n, entryIds) => {
      toast(tr(`已将 ${n} 篇移入回收站`, `Moved ${n} ${n === 1 ? 'paper' : 'papers'} to trash`), 'ok');
      setSelEntry((old) => (old && entryIds.includes(old.id) ? null : old));
      setSelected(new Map());
      setSelectMode(false);
      invalidate();
    },
    onError: (e) => toast(`${tr('删除失败：', 'Couldn’t delete: ')}${errText(e)}`, 'error'),
  });

  const exportMutation = useMutation({
    mutationFn: (format: CitationFormat) =>
      api.downloadPersonalCitations({ format, ids: [...selected.values()] }),
    onSuccess: (blob, format) => {
      saveBlob(
        blob,
        format === 'bibtex' ? 'polaris-my-library-citations.bib' : 'polaris-my-library-citations.json',
      );
      toast(tr(`已导出 ${selected.size} 篇`, `Exported ${selected.size} ${selected.size === 1 ? 'paper' : 'papers'}`), 'ok');
    },
    onError: (e) => toast(`${tr('导出失败：', 'Couldn’t export: ')}${errText(e)}`, 'error'),
  });

  const clearMutation = useMutation({
    mutationFn: () => api.clearLibraryVisits(),
    onSuccess: () => {
      setClearOpen(false);
      setSelEntry(null);
      toast(tr('已清空浏览记录', 'History cleared'), 'ok');
      invalidate();
    },
    onError: (e) => toast(`${tr('清空失败：', 'Couldn’t clear history: ')}${errText(e)}`, 'error'),
  });

  const busy = toggleMutation.isPending || purgeMutation.isPending || bulkUnsaveMutation.isPending;

  return (
    <div
      className="page fadeup page-fill"
      style={{ maxWidth: 1360, paddingBottom: 24 }}
    >
      <header className="dn lw-head">
        <div className="dn-top">
          <h1 className="dn-title">{tr('我的文献库', 'My library')}</h1>
          <div className="dn-actions lw-actions">
            <button type="button" className="btn btn-ghost sm" onClick={() => setAddOpen(true)} data-testid="mine-add">
              <Icon name="plus" size={13} />
              <span className="lw-hide-narrow">{tr('添加论文', 'Add papers')}</span>
            </button>
            <DotsMenu
              label={tr('我的文献库的更多操作', 'More for My library')}
              items={[
                { key: 'trash', label: tr('回收站', 'Trash'), icon: 'trash', onSelect: () => setTrashOpen(true) },
                {
                  key: 'clear',
                  label: tr('清空浏览记录…', 'Clear reading history…'),
                  icon: 'x',
                  danger: true,
                  separated: true,
                  disabled: !historyTotal,
                  onSelect: () => setClearOpen(true),
                },
              ]}
            />
          </div>
        </div>
        <div className="lw-meta">
          {tr('收藏、读过和在每日新论文里赞过的论文，以及你发表的论文。', 'Papers you saved, read or liked in daily papers, and your own publications.')}
        </div>
        <nav className="dn-tabs" role="tablist" aria-label={tr('我的文献库', 'My library')}>
          {(
            [
              { key: 'saved', label: tr('收藏', 'Saved'), count: savedTotal },
              { key: 'history', label: tr('最近读过', 'Recently read'), count: historyTotal },
              { key: 'liked', label: tr('来自每日新论文', 'Liked') },
              { key: 'chat', label: tr('问答', 'Ask') },
              { key: 'publications', label: tr('我发表的', 'My publications'), count: pendingCount || undefined, countHint: true },
            ] as { key: PageTab; label: string; count?: number; countHint?: boolean }[]
          ).map((t) => (
            <button
              key={t.key}
              type="button"
              role="tab"
              aria-selected={t.key === tab}
              className={'dn-tab' + (t.key === tab ? ' is-active' : '')}
              data-testid={`mine-tab-${t.key}`}
              onClick={() => setTab(t.key)}
              title={t.countHint && t.count ? tr(`${t.count} 篇等你确认`, `${t.count} waiting for you to confirm`) : undefined}
            >
              {t.label}
              {t.count !== undefined && (
                <span className="lw-count" style={t.countHint ? { color: 'var(--accent-text)', fontWeight: 600 } : undefined}>
                  {t.count}
                </span>
              )}
            </button>
          ))}
        </nav>
      </header>

      {/* —— 卡片容器（同文献追踪的论文库外壳） —— */}
      <div
        className="card split-card literature-workspace-card"
      >
        {tab === 'chat' ? (
          /* ======== 个人文献库对话 ======== */
          <PersonalChatTab />
        ) : tab === 'liked' ? (
          /* ======== 我赞过的（每日新论文，保留 7 天） ======== */
          <DailyLikedTab />
        ) : tab === 'publications' ? (
          /* ======== 我发表的 ======== */
          profileQuery.isLoading ? (
            <LoadingState rows={4} />
          ) : profileQuery.isError ? (
            <div className="scroll" style={{ overflowY: 'auto', flex: 1, padding: '18px 20px 28px' }}>
              <EmptyState
                compact
                icon="x"
                title={tr('无法加载作者信息', 'Couldn’t load your author profile')}
                desc={tr('请确认本机引擎正在运行，然后重试。', 'Make sure the local engine is running, then try again.')}
                action={
                  <button className="btn btn-soft sm" onClick={() => void profileQuery.refetch()}>
                    {tr('重试', 'Retry')}
                  </button>
                }
              />
            </div>
          ) : !profile || editingAuthor ? (
            /* 未填署名信息 / 修改中 → 表单占满整卡（不用双栏） */
            <div className="scroll" style={{ overflowY: 'auto', flex: 1, padding: '18px 20px 28px' }}>
              <AuthorBindWizard
                profile={profile}
                onDone={() => setEditingAuthor(false)}
                onCancel={profile ? () => setEditingAuthor(false) : undefined}
              />
            </div>
          ) : (
            /* 已填 → 左栏列表 + 待确认，右栏详情 */
            <div className={'split lib-split' + (selPub ? ' has-selection' : '')}>
              <div className="split-list">
                <div className="scroll" style={{ overflowY: 'auto', flex: 1, padding: '14px 14px 24px' }}>
                  <PublicationsTab
                    profile={profile}
                    selectedId={selPub?.id ?? null}
                    onSelect={setSelPub}
                    onEditProfile={() => setEditingAuthor(true)}
                  />
                </div>
              </div>
              <div className="split-detail">
                {selPub ? (
                  <LibraryDetailPane key={selPub.id} paperId={selPub.paper_id} snapshot={pubSnapshot(selPub)} onBack={() => setSelPub(null)} />
                ) : (
                  <PickHint />
                )}
              </div>
            </div>
          )
        ) : (
          /* ======== 我的收藏 / 浏览记录 ======== */
          <div className={'split lib-split' + (shownEntry ? ' has-selection' : '')}>
            {/* —— 左：列表 —— */}
            <div className="split-list">
              {/* 工具栏：搜索 + 按意思搜 + 更多筛选，下面一行排序 */}
              <div className="pl-tools">
                <div className="row gap8">
                  <SearchInput
                    value={qInput}
                    onChange={setQInput}
                    placeholder={
                      semanticOn && tab === 'saved'
                        ? tr('用一句话描述要找的内容', 'Describe what you’re looking for')
                        : tr('搜索标题、作者', 'Search titles, authors')
                    }
                  />
                  <SemanticSwitch
                    checked={semanticOn && tab === 'saved'}
                    onChange={setSemanticOn}
                    disabled={tab !== 'saved'}
                    title={
                      tab === 'saved'
                        ? tr(
                            '按意思搜索收藏的论文',
                            'Search saved papers by meaning',
                          )
                        : tr('浏览记录只支持关键词搜索', 'History supports keyword search only')
                    }
                  />
                  <AdvancedToggle
                    open={advOpen}
                    active={advActive}
                    onToggle={() => setAdvOpen((o) => !o)}
                    title={tr('高级检索', 'Advanced search')}
                  />
                </div>

                {advOpen && (
                  <div style={semantic ? { opacity: 0.45, pointerEvents: 'none' } : undefined}>
                    <AdvancedPanel onClear={advActive ? clearAdvanced : undefined}>
                      <YearRangeField
                        label={tr('年份', 'Year')}
                        from={yearFrom}
                        to={yearTo}
                        onFrom={setYearFrom}
                        onTo={setYearTo}
                      />
                      <div className="row gap8">
                        <FilterInput
                          value={author}
                          onChange={setAuthor}
                          placeholder={tr('作者', 'Author')}
                        />
                        <FilterInput
                          value={venue}
                          onChange={setVenue}
                          placeholder={tr('期刊或会议', 'Venue')}
                        />
                      </div>
                      <FilterInput
                        value={affiliation}
                        onChange={setAffiliation}
                        placeholder={tr('机构', 'Affiliation')}
                        title={tr(
                          '原文已删除的条目无法匹配',
                          'Entries whose paper was deleted won’t match',
                        )}
                      />
                      {/* 我的标签 / 阅读状态 / 星标同样记在论文那边，源论文已删的条目匹配不到 */}
                      <MyTagField value={myTag} onChange={setMyTag} />
                      <ReadingStatusField value={readingStatus} onChange={setReadingStatus} />
                      <label
                        className="row gap6"
                        style={{ fontSize: 12, color: 'var(--text-2)', cursor: 'pointer', alignItems: 'center' }}
                      >
                        <input type="checkbox" checked={starred} onChange={(e) => setStarred(e.target.checked)} />
                        {tr('只看星标', 'Starred only')}
                      </label>
                    </AdvancedPanel>
                  </div>
                )}

                <div className="pl-quiet" style={semantic ? { opacity: 0.45, pointerEvents: 'none' } : undefined}>
                  {/* 排序用一个安静的下拉，和文献库的论文列表一样 */}
                  <select
                    className="pl-sort"
                    style={{ marginLeft: 0 }}
                    value={sort}
                    onChange={(e) => setSort(e.target.value as LibrarySort)}
                    aria-label={tr('排序', 'Sort')}
                  >
                    {SORTS.map((s) => (
                      <option key={s.v} value={s.v}>
                        {tr(s.zh, s.en)}
                      </option>
                    ))}
                  </select>
                </div>

                {/* 语义检索提示：回退关键词 / 覆盖范围说明 */}
                {semantic && data?.mode_used === 'keyword' && (
                  <div style={{ marginTop: 8, fontSize: 11, color: 'var(--warn-tx, var(--text-3))' }}>
                    {tr(
                      '语义检索暂不可用，已改用关键词搜索。',
                      'Semantic search is unavailable, so keyword search was used.',
                    )}
                  </div>
                )}
                {semantic && data?.mode_used === 'semantic' && (
                  <div style={{ marginTop: 8, fontSize: 11, color: 'var(--text-3)' }}>
                    {tr(
                      '部分论文尚未建立索引，结果可能不全。',
                      'Some papers aren’t indexed yet, so results may be incomplete.',
                    )}
                  </div>
                )}
              </div>

              {/* 列表（自滚动） */}
              <div className="scroll" style={{ overflowY: 'auto', flex: 1 }}>
                {listQuery.isLoading ? (
                  <LoadingState rows={5} />
                ) : listQuery.isError ? (
                  <EmptyState
                    compact
                    icon="x"
                    title={tr('无法加载我的文献库', 'Couldn’t load your library')}
                    desc={tr('请确认本机引擎正在运行，然后重试。', 'Make sure the local engine is running, then try again.')}
                    action={
                      <button className="btn btn-soft sm" onClick={() => void listQuery.refetch()}>
                        {tr('重试', 'Retry')}
                      </button>
                    }
                  />
                ) : entries.length === 0 ? (
                  <EmptyState
                    compact
                    icon="bookmark"
                    title={
                      q || advActive
                        ? tr('没有匹配的文献', 'No matching papers')
                        : tab === 'saved'
                          ? tr('还没有收藏的文献', 'Nothing saved yet')
                          : tr('还没有浏览记录', 'No reading history yet')
                    }
                    desc={
                      q || advActive
                        ? tr('换个关键词或放宽筛选条件。', 'Try another keyword or loosen the filters.')
                        : tab === 'saved'
                          ? tr(
                              '添加论文，或在阅读页点书签收藏。',
                              'Add a paper, or bookmark one while reading.',
                            )
                          : tr(
                              '打开过的论文会出现在这里。',
                              'Papers you open appear here.',
                            )
                    }
                    action={
                      tab === 'saved' && !q && !advActive ? (
                        <button className="btn btn-soft sm" onClick={() => setAddOpen(true)}>
                          <Icon name="plus" size={13} />
                          {tr('添加论文', 'Add papers')}
                        </button>
                      ) : undefined
                    }
                  />
                ) : (
                  entries.map((entry) => (
                    <EntryRow
                      key={entry.id}
                      entry={entry}
                      tab={tab}
                      active={entry.id === selEntry?.id}
                      busy={busy}
                      selectMode={selectMode}
                      checked={selected.has(entry.id)}
                      onToggleCheck={() =>
                        setSelected((old) => {
                          const pid = entry.last_paper_id;
                          if (pid === null) return old;
                          const next = new Map(old);
                          if (next.has(entry.id)) next.delete(entry.id);
                          else next.set(entry.id, pid);
                          return next;
                        })
                      }
                      onSelect={() => setSelEntry(entry)}
                      onToggleSave={() => toggleMutation.mutate(entry)}
                      onPurge={() => purgeMutation.mutate(entry)}
                    />
                  ))
                )}
              </div>

              {/* 底部分页栏（语义检索不分页） */}
              {!semantic && data && data.total > PAGE_SIZE && (
                <div
                  className="row gap12"
                  style={{
                    padding: '9px 14px',
                    borderTop: '0.5px solid var(--border)',
                    justifyContent: 'center',
                    flexShrink: 0,
                  }}
                >
                  <button className="btn btn-ghost sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
                    <Icon name="chevron" size={12} style={{ transform: 'rotate(180deg)' }} />
                    {tr('上一页', 'Prev')}
                  </button>
                  <span style={{ fontSize: 'var(--fs-sm)', color: 'var(--text-3)' }}>
                    {tr(`第 ${page} / ${totalPages} 页`, `Page ${page} / ${totalPages}`)}
                  </span>
                  <button
                    className="btn btn-ghost sm"
                    disabled={page >= totalPages}
                    onClick={() => setPage((p) => p + 1)}
                  >
                    {tr('下一页', 'Next')}
                    <Icon name="chevron" size={12} />
                  </button>
                </div>
              )}

              {/* —— 底栏：数量 + 多选（和文献库的论文列表一样） —— */}
              <div className="pl-foot">
                {selectMode ? (
                  <>
                    <span>{tr(`已选 ${selected.size} 篇`, `${selected.size} selected`)}</span>
                    <button
                      className="btn btn-danger-soft xs"
                      disabled={selected.size === 0 || bulkUnsaveMutation.isPending}
                      onClick={() => bulkUnsaveMutation.mutate([...selected.keys()])}
                    >
                      {tr('移入回收站', 'Move to trash')}
                    </button>
                    <ExportDropdown
                      sm
                      placement="up"
                      align="left"
                      busy={exportMutation.isPending}
                      disabled={selected.size === 0}
                      items={citationExportItems((format) => exportMutation.mutate(format))}
                    />
                    <button
                      className="btn btn-plain xs"
                      style={{ marginLeft: 'auto' }}
                      onClick={() => {
                        setSelectMode(false);
                        setSelected(new Map());
                      }}
                    >
                      {tr('完成', 'Done')}
                    </button>
                  </>
                ) : (
                  <>
                    <span data-testid="mine-count">
                      {data
                        ? q || advActive
                          ? tr(`${data.total} 篇符合`, `${data.total} ${data.total === 1 ? 'match' : 'matches'}`)
                          : tr(`共 ${data.total} 篇`, `${data.total} ${data.total === 1 ? 'paper' : 'papers'}`)
                        : ''}
                    </span>
                    {/* 多选只对收藏有意义：浏览记录是流水，不做批量 */}
                    {tab === 'saved' && (
                      <button
                        className="btn btn-plain xs"
                        style={{ marginLeft: 'auto' }}
                        disabled={entries.length === 0}
                        onClick={() => {
                          setSelectMode(true);
                          setSelected(new Map());
                        }}
                      >
                        <Icon name="check" size={12} />
                        {tr('多选', 'Select')}
                      </button>
                    )}
                  </>
                )}
              </div>
            </div>

            {/* —— 右：详情 —— */}
            <div className="split-detail">
              {shownEntry ? (
                <LibraryDetailPane
                  key={shownEntry.id}
                  paperId={shownEntry.last_paper_id}
                  snapshot={entrySnapshot(shownEntry)}
                  entryId={shownEntry.id}
                  onBack={() => setSelEntry(null)}
                  onFilterAuthor={filterByAuthor}
                  onFilterAffiliation={filterByAffiliation}
                />
              ) : (
                <PickHint />
              )}
            </div>
          </div>
        )}
      </div>

      {/* —— 添加文献（arXiv 编号 / DOI / BibTeX） —— */}
      <AddToLibraryModal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onAdded={(entry) => {
          // 加进来的一律进「我的收藏」：切过去并选中，右栏直接看到这一条
          setTab('saved');
          setSelEntry(entry);
          invalidate();
        }}
      />

      {/* —— 清空浏览记录确认 —— */}
      <ConfirmModal
        open={clearOpen}
        onClose={() => setClearOpen(false)}
        title={tr('清空浏览记录？', 'Clear reading history?')}
        message={tr(
          `${historyTotal ?? ''} 条读过的记录会被删除，收藏不受影响。`,
          `${historyTotal ?? ''} history entries will be deleted. Saved papers stay.`,
        )}
        confirmText={tr('清空', 'Clear')}
        danger
        busy={clearMutation.isPending}
        onConfirm={() => clearMutation.mutate()}
      />

      {/* —— 回收站（取消收藏的条目：召回 / 彻底删除 / 清空） —— */}
      <PersonalTrashModal open={trashOpen} onClose={() => setTrashOpen(false)} />
    </div>
  );
}
