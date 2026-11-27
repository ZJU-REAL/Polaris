import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Icon } from '../../components/ui/Icon';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { toast } from '../../components/ui/Toast';
import { Markdown, type WikiLinkHandler } from '../../lib/markdown';
import { api, type ConceptCategory, type ConceptRead, type UnconnectedConceptPair } from '../../lib/api';
import { tr } from '../../lib/i18n';
import { errorText } from '../../lib/errors';
import { useIsCompact } from '../../lib/useBreakpoint';
import { PaperRow } from '../shared/PaperRow';
import { categoryMeta, CONCEPT_CATEGORY, SearchInput, useDebounced } from './shared';
import { KnBack, KnLinks, KnQuietTabs, KnSection } from './knowledgeParts';

/* ============================================================
   概念：左边列表（搜索 + 类别），右边详情（定义 + 正文 + 提到它的论文 + 相关概念）。
   和「论文」页签同一套样子，窄屏一次只看一边。
   ============================================================ */

type CategoryFilter = 'all' | ConceptCategory;

const CATEGORY_FILTERS: CategoryFilter[] = [
  'all',
  'method',
  'architecture',
  'methodology',
  'problem',
  'metric',
  'dataset',
  'other',
];

export interface ConceptsTabProps {
  /** 课题 id（给定时列表与概念补建走 project 作用域端点）。 */
  pid?: string;
  /** 库作用域：给定时列表与概念补建走 /libraries/{id}/* 端点。 */
  libraryId?: string;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onOpenPaper: (id: string) => void;
  /** wiki 双链 [[概念名]] 点击 → 按名称跳概念 */
  onWikiLink: WikiLinkHandler;
}

function ConceptRow({ c, active, onClick }: { c: ConceptRead; active: boolean; onClick: () => void }) {
  const meta = categoryMeta(c.category);
  return (
    <PaperRow
      title={c.name}
      meta={[tr(meta.zh, meta.en), tr(`${c.paper_count} 篇论文`, c.paper_count === 1 ? '1 paper' : `${c.paper_count} papers`)]}
      summary={c.definition}
      active={active}
      onClick={onClick}
      testId="concept-row"
    />
  );
}

/** 可能相关的概念组合：两个概念常和同一批概念一起出现，却从没出现在同一篇论文里。
    占用右侧详情区；点任一概念名跳到它的详情。 */
function ConceptPairsPane({
  libraryId,
  onOpenConcept,
  onBack,
}: {
  libraryId: string;
  onOpenConcept: (id: string) => void;
  onBack: () => void;
}) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['lib-concept-pairs', libraryId],
    queryFn: () => api.listLibraryConceptPairs(libraryId),
    retry: false,
  });
  const pairs: UnconnectedConceptPair[] = data ?? [];

  return (
    <div className="scroll fadeup pd-pane" data-testid="concept-pairs">
      <KnBack onBack={onBack} />
      <div className="pd-kicker">{tr('概念', 'Concepts')}</div>
      <h1 className="pd-title">{tr('可能相关的概念组合', 'Concepts that may be related')}</h1>
      <p className="kn-note" style={{ marginTop: 0 }}>
        {tr(
          '两个概念常和同一批概念一起出现，却还没有论文同时研究它们。',
          'They keep company with the same concepts, but no paper studies them together yet.',
        )}
      </p>

      {isLoading ? (
        <LoadingState rows={4} />
      ) : isError ? (
        <EmptyState
          compact
          icon="x"
          title={tr('无法加载概念组合', 'Couldn’t load concept pairs')}
          desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
        />
      ) : pairs.length === 0 ? (
        <EmptyState
          compact
          icon="layers"
          title={tr('还没有这样的组合', 'No such pairs yet')}
          desc={tr('论文和概念多起来后会出现。', 'They show up as the library grows.')}
        />
      ) : (
        <ul className="kn-links" style={{ marginTop: 16, maxWidth: 760 }}>
          {pairs.map((p) => (
            <li key={`${p.concept_a.id}-${p.concept_c.id}`} style={{ padding: '10px 2px' }}>
              <div className="kn-words" style={{ fontWeight: 500 }}>
                <span>
                  <button type="button" className="kn-word" onClick={() => onOpenConcept(p.concept_a.id)}>
                    {p.concept_a.name}
                  </button>
                  <span className="kn-word-note">{tr('和', 'and')}</span>{' '}
                  <button type="button" className="kn-word" onClick={() => onOpenConcept(p.concept_c.id)}>
                    {p.concept_c.name}
                  </button>
                </span>
              </div>
              {p.bridges.length > 0 && (
                <div className="kn-source" style={{ marginTop: 2 }}>
                  {tr('都常和这些一起出现：', 'Both appear with ')}
                  {p.bridges.slice(0, 5).map((b, i) => (
                    <span key={b.id}>
                      {i > 0 && tr('、', ', ')}
                      <button type="button" className="kn-word" onClick={() => onOpenConcept(b.id)}>
                        {b.name}
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** 概念详情正文。库内概念库 tab 与独立概念页 `/concepts/:id` 共用同一个组件，
    差别只在带不带 libraryId（带＝该库视角，不带＝全平台视角）。
    和论文详情同一个骨架：出处一行 · 标题 · 要点（定义）· 小节。 */
export function ConceptDetailPane({
  conceptId,
  libraryId,
  onOpenPaper,
  onOpenConcept,
  onWikiLink,
  onBack,
}: {
  conceptId: string;
  /** 当前所在的库；带上后关联论文只列这个库里的（词条本身全平台一份）。 */
  libraryId?: string;
  onOpenPaper: (id: string) => void;
  onOpenConcept: (id: string) => void;
  onWikiLink: WikiLinkHandler;
  /** 窄屏回到列表 */
  onBack?: () => void;
}) {
  const { data: concept, isLoading, isError } = useQuery({
    // 库作用域进 key：换库要重新拉（关联论文那段不一样）
    queryKey: ['concept', conceptId, libraryId ?? null],
    queryFn: () => api.getConcept(conceptId, libraryId),
    retry: false,
  });

  if (isLoading) return <LoadingState rows={4} />;
  if (isError || !concept) {
    return (
      <EmptyState
        compact
        icon="x"
        title={tr('无法加载这个概念', 'Couldn’t load this concept')}
        desc={tr('它可能已被删除，或本机引擎未运行。', 'It may have been deleted, or the local engine isn’t running.')}
      />
    );
  }

  const meta = categoryMeta(concept.category);
  // 数量以列出来的论文为准：词条上的计数可能含已移出这个库的论文
  const n = libraryId ? concept.papers.length : concept.paper_count;

  return (
    <div className="scroll fadeup pd-pane" key={concept.id} data-testid="concept-detail">
      {onBack && <KnBack onBack={onBack} />}
      <div className="pd-kicker">
        <span>{tr(`${meta.zh}概念`, `${meta.en}`)}</span>
        <span aria-hidden>·</span>
        <span>{tr(`${n} 篇论文提到`, n === 1 ? 'In 1 paper' : `In ${n} papers`)}</span>
      </div>
      <h1 className="pd-title">{concept.name}</h1>

      {concept.definition && (
        <div className="pd-key" data-testid="concept-definition">
          <div className="pd-key-label">{tr('定义', 'Definition')}</div>
          <div className="pd-key-body">{concept.definition}</div>
        </div>
      )}

      {concept.wiki_content && (
        <div className="pd-prose" style={{ marginTop: 18 }}>
          <Markdown source={concept.wiki_content} onWikiLink={onWikiLink} />
        </div>
      )}

      <KnSection title={tr('提到它的论文', 'Papers that mention it')} count={concept.papers.length || undefined}>
        {concept.papers.length ? (
          <KnLinks
            testId="concept-papers"
            items={concept.papers.map((p) => ({ id: p.id, title: p.title, meta: p.year }))}
            onOpen={onOpenPaper}
          />
        ) : (
          <span className="pd-fact-note">{tr('还没有论文提到它', 'No papers mention it yet')}</span>
        )}
      </KnSection>

      {concept.related.length > 0 && (
        <KnSection title={tr('相关概念', 'Related concepts')}>
          <div className="kn-words">
            {concept.related.map((r) => (
              <button key={r.id} type="button" className="kn-word" onClick={() => onOpenConcept(r.id)}>
                {r.name}
              </button>
            ))}
          </div>
        </KnSection>
      )}
    </div>
  );
}

export function ConceptsTab({
  pid,
  libraryId,
  selectedId,
  onSelect,
  onOpenPaper,
  onWikiLink,
}: ConceptsTabProps) {
  const queryClient = useQueryClient();
  const [category, setCategory] = useState<CategoryFilter>('all');
  // 未连接概念对面板（仅库作用域有此入口；选中概念时自动关掉）
  const [showPairs, setShowPairs] = useState(false);
  const [qInput, setQInput] = useState('');
  const q = useDebounced(qInput.trim());

  const opts = { category: category === 'all' ? undefined : category, q: q || undefined } as const;
  const { data, isLoading, isError } = useQuery({
    queryKey: libraryId ? ['lib-concepts', libraryId, category, q] : ['concepts', pid, category, q],
    queryFn: () => (libraryId ? api.listLibraryConcepts(libraryId, opts) : api.listConcepts(pid!, opts)),
    retry: false,
  });
  const concepts = useMemo(() => data ?? [], [data]);

  // 全库概念补建：编译过但概念没上链的历史论文（比如批量任务中断）从这里补。
  // 只有能管理这个库的人看得到；库作用域优先走 /libraries 端点，否则回落课题端点。
  const canRelink = !!(libraryId || pid);
  const relinkMutation = useMutation({
    mutationFn: () => (libraryId ? api.relinkLibraryConcepts(libraryId) : api.relinkConcepts(pid!)),
    onSuccess: (r) => {
      // 报「收录了几个」而不是「新建了几个」：新建的绝大多数是还没够格的候选词条
      const dropped = r.concepts_rejected
        ? tr(`，移除 ${r.concepts_rejected} 个无效词条`, `, removed ${r.concepts_rejected} invalid entries`)
        : '';
      if (r.concepts_promoted === 0 && r.links_created === 0 && r.concepts_rejected === 0) {
        toast(
          tr(`已检查 ${r.papers} 篇论文，没有遗漏`, `Checked ${r.papers} papers. Nothing was missing.`),
          'info',
        );
      } else {
        toast(
          tr(
            `新增 ${r.concepts_promoted} 个概念，补上 ${r.links_created} 条论文关联${dropped}`,
            `Added ${r.concepts_promoted} concepts and ${r.links_created} paper links${dropped}`,
          ),
          'ok',
        );
      }
      // 两种作用域的 queryKey 形状不同，按当前作用域刷新对应的那组
      if (libraryId) {
        void queryClient.invalidateQueries({ queryKey: ['lib-concepts', libraryId] });
        void queryClient.invalidateQueries({ queryKey: ['papers', libraryId] });
        void queryClient.invalidateQueries({ queryKey: ['lib-papers', libraryId] });
      } else {
        void queryClient.invalidateQueries({ queryKey: ['concepts', pid] });
        void queryClient.invalidateQueries({ queryKey: ['papers', pid] });
      }
      void queryClient.invalidateQueries({ queryKey: ['concept'] });
      void queryClient.invalidateQueries({ queryKey: ['paper'] });
    },
    onError: (e) => toast(`${tr('没能补全概念：', 'Couldn’t refresh concepts: ')}${errorText(e)}`, 'error'),
  });

  // 宽屏默认选中第一个；窄屏一次只看一边，先给列表
  const compact = useIsCompact();
  const firstId = concepts[0]?.id ?? null;
  useEffect(() => {
    if (!compact && !selectedId && firstId) onSelect(firstId);
  }, [compact, selectedId, firstId, onSelect]);

  const categoryOptions = CATEGORY_FILTERS.map((f) => ({
    v: f,
    label: f === 'all' ? tr('全部', 'All') : tr(CONCEPT_CATEGORY[f].zh, CONCEPT_CATEGORY[f].en),
  }));
  const showingDetail = showPairs || !!selectedId;

  return (
    <div className={'split lib-split' + (showingDetail ? ' has-selection' : '')}>
      <div className="split-list">
        <div className="kn-tools">
          <div className="kn-search">
            <SearchInput value={qInput} onChange={setQInput} placeholder={tr('搜索概念', 'Search concepts')} />
          </div>
          <div className="pl-quiet">
            <KnQuietTabs label={tr('类别', 'Category')} options={categoryOptions} value={category} onChange={setCategory} />
          </div>
        </div>

        <div className="kn-list scroll" data-testid="concepts-list">
          {isLoading ? (
            <LoadingState rows={5} />
          ) : isError ? (
            <EmptyState
              compact
              icon="x"
              title={tr('无法加载概念', 'Couldn’t load concepts')}
              desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
            />
          ) : concepts.length === 0 ? (
            <EmptyState
              compact
              icon="layers"
              title={q || category !== 'all' ? tr('没有匹配的概念', 'No matching concepts') : tr('还没有概念', 'No concepts yet')}
              desc={
                q || category !== 'all'
                  ? undefined
                  : tr('概念从论文解读里整理出来。', 'Concepts are drawn from paper summaries.')
              }
              action={
                q || category !== 'all' || !canRelink ? undefined : (
                  <button
                    className="btn btn-soft sm"
                    disabled={relinkMutation.isPending}
                    onClick={() => relinkMutation.mutate()}
                  >
                    {relinkMutation.isPending
                      ? tr('整理中…', 'Working…')
                      : tr('从解读里整理概念', 'Find concepts in summaries')}
                  </button>
                )
              }
            />
          ) : (
            concepts.map((c) => (
              <ConceptRow
                key={c.id}
                c={c}
                active={!showPairs && c.id === selectedId}
                // 概念组合开着时点列表 = 想看这个概念：先关组合再选中
                onClick={() => {
                  setShowPairs(false);
                  onSelect(c.id);
                }}
              />
            ))
          )}
        </div>

        <div className="pl-foot">
          <span data-testid="concepts-count">
            {concepts.length
              ? tr(`共 ${concepts.length} 个`, concepts.length === 1 ? '1 concept' : `${concepts.length} concepts`)
              : ''}
          </span>
          {libraryId && (
            <button
              type="button"
              className={'btn btn-plain xs' + (showPairs ? ' is-on' : '')}
              style={{ marginLeft: 'auto' }}
              aria-pressed={showPairs}
              data-testid="concept-pairs-open"
              onClick={() => setShowPairs(true)}
            >
              {tr('可能相关的组合', 'Possible pairs')}
            </button>
          )}
          {canRelink && (
            <button
              type="button"
              className="btn btn-plain xs"
              style={libraryId ? undefined : { marginLeft: 'auto' }}
              title={tr('把已有解读里漏掉的概念补上', 'Pick up concepts missed in existing summaries')}
              disabled={relinkMutation.isPending}
              onClick={() => relinkMutation.mutate()}
            >
              <Icon
                name="refresh"
                size={12}
                style={relinkMutation.isPending ? { animation: 'spin 1s linear infinite' } : undefined}
              />
              {tr('补全', 'Refresh')}
            </button>
          )}
        </div>
      </div>

      <div className="split-detail">
        {showPairs && libraryId ? (
          <ConceptPairsPane
            libraryId={libraryId}
            onOpenConcept={(id) => {
              setShowPairs(false);
              onSelect(id);
            }}
            onBack={() => setShowPairs(false)}
          />
        ) : selectedId ? (
          <ConceptDetailPane
            conceptId={selectedId}
            libraryId={libraryId}
            onOpenPaper={onOpenPaper}
            onOpenConcept={onSelect}
            onWikiLink={onWikiLink}
            onBack={() => onSelect('')}
          />
        ) : (
          <div className="empty" style={{ margin: 'auto' }}>
            {tr('从列表中选择一个概念', 'Select a concept from the list')}
          </div>
        )}
      </div>
    </div>
  );
}
