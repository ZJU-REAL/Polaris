import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { Icon } from '../../components/ui/Icon';
import { api, type MethodCard, type MethodSearchMode } from '../../lib/api';
import { tr } from '../../lib/i18n';
import { useIsCompact } from '../../lib/useBreakpoint';
import { PaperFact, PaperFacts } from '../shared/PaperDetail';
import { PaperRow } from '../shared/PaperRow';
import { ExtractFromFullText } from './ExtractFromFullText';
import { KnBack, KnQuietTabs } from './knowledgeParts';

/* ============================================================
   方法库（#663）：库内论文的「做法」视图。左边一篇一行，右边这篇的方法。
   每张卡是一篇论文的方法五元组（目的 / 机制 / 基线 / 数据集 / 流程），
   由后台从全文自动抽取（method@1 schema）。搜索走 purpose–mechanism
   双轴向量：「找同类做法」= 目的相近；「找异类机制」= 目的相近但
   换了路子的做法——类比检索，找灵感用。
   ============================================================ */

/** 内置口径的五项：界面对它们有自己的中英文案，不走包提供的 label。 */
const BUILTIN_FIELD_NAMES = new Set(['purpose', 'mechanism', 'baseline', 'dataset', 'protocol']);

/** 包字段的值可能是文本、字符串数组，或结构化条目（如「指标/数值/条件」三元组）。 */
function renderFieldValue(value: unknown): ReactNode {
  if (value === null || value === undefined) return null;
  if (Array.isArray(value)) {
    if (value.length === 0) return null;
    if (typeof value[0] === 'string') return (value as string[]).join(tr('；', '; '));
    // entries：每条是白名单键的对象，按键序拼成一行，键名不再重复展示
    return (value as Record<string, unknown>[])
      .map((entry) =>
        Object.values(entry)
          .filter((v) => v !== null && v !== undefined && v !== '')
          .join(' · '),
      )
      .join(tr('；', '; '));
  }
  return String(value);
}

/** 方法卡的事实行：标签在左，内容在右；没内容不渲染。 */
function cardFacts(card: MethodCard): { key: string; label: string; value: ReactNode }[] {
  const out: { key: string; label: string; value: ReactNode }[] = [];
  if (card.purpose) out.push({ key: 'purpose', label: tr('想解决什么', 'Goal'), value: card.purpose });
  if (card.mechanism) out.push({ key: 'mechanism', label: tr('怎么做', 'Approach'), value: card.mechanism });
  if (card.baseline.length > 0) out.push({ key: 'baseline', label: tr('对比对象', 'Baselines'), value: card.baseline.join(tr('；', '; ')) });
  if (card.dataset.length > 0) out.push({ key: 'dataset', label: tr('数据集', 'Datasets'), value: card.dataset.join(tr('；', '; ')) });
  if (card.protocol) out.push({ key: 'protocol', label: tr('实验流程', 'Procedure'), value: card.protocol });
  // 学科包换上的字段。上面五项是内置口径、界面有自己的中英文案，所以这里
  // 只补它们之外的——写死五项的话，结构工程的 构件/作用/分析/验证 一个都不显示
  for (const f of card.fields ?? []) {
    if (BUILTIN_FIELD_NAMES.has(f.name)) continue;
    const v = renderFieldValue(f.value);
    if (v) out.push({ key: f.name, label: f.label || f.name, value: v });
  }
  return out;
}

function MethodDetail({
  card,
  searching,
  onOpenPaper,
  onBack,
}: {
  card: MethodCard;
  searching: boolean;
  onOpenPaper: (id: string) => void;
  onBack: () => void;
}) {
  const facts = cardFacts(card);
  return (
    <div className="scroll fadeup pd-pane" key={card.paper_id} data-testid="method-detail">
      <KnBack onBack={onBack} />
      <div className="pd-kicker">
        <span>{tr('方法', 'Method')}</span>
        {searching && typeof card.similarity === 'number' && (
          <>
            <span aria-hidden>·</span>
            <span>{tr(`目的相近度 ${card.similarity.toFixed(2)}`, `Goal similarity ${card.similarity.toFixed(2)}`)}</span>
          </>
        )}
      </div>
      <h1 className="pd-title">{card.title}</h1>
      <div className="pd-actions">
        <button type="button" className="btn btn-ghost sm" onClick={() => onOpenPaper(card.paper_id)}>
          <Icon name="book" size={13} />
          {tr('打开论文', 'Open paper')}
        </button>
      </div>
      <div className="kn-facts">
        <PaperFacts>
          {facts.map((f) => (
            <PaperFact key={f.key} label={f.label}>
              <span>{f.value}</span>
            </PaperFact>
          ))}
        </PaperFacts>
      </div>
      <p className="kn-note">{tr('由 AI 从论文全文整理，引用前请对照原文。', 'Drawn from the full text by AI. Check the paper before citing.')}</p>
    </div>
  );
}

export function MethodsTab({
  libraryId,
  onOpenPaper,
}: {
  libraryId: string;
  onOpenPaper: (id: string) => void;
}) {
  const [input, setInput] = useState('');
  const [query, setQuery] = useState('');
  const [mode, setMode] = useState<MethodSearchMode>('same_purpose');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const compact = useIsCompact();

  const listQuery = useQuery({
    queryKey: ['library-methods', libraryId],
    queryFn: () => api.listLibraryMethods(libraryId),
    enabled: !query,
    retry: false,
  });
  const searchQuery = useQuery({
    queryKey: ['library-methods-search', libraryId, query, mode],
    queryFn: () => api.searchLibraryMethods(libraryId, { q: query, mode }),
    enabled: !!query,
    retry: false,
  });

  const searching = !!query;
  const cards = useMemo(
    () => (searching ? (searchQuery.data?.items ?? []) : (listQuery.data ?? [])),
    [searching, searchQuery.data, listQuery.data],
  );
  const loading = searching ? searchQuery.isLoading : listQuery.isLoading;
  const error = searching ? searchQuery.isError : listQuery.isError;
  const selected = cards.find((c) => c.paper_id === selectedId) ?? null;

  // 宽屏默认选中第一张；窄屏先给列表
  useEffect(() => {
    if (compact || cards.length === 0) return;
    if (!selectedId || !cards.some((c) => c.paper_id === selectedId)) setSelectedId(cards[0]!.paper_id);
  }, [compact, cards, selectedId]);

  const submit = () => setQuery(input.trim());

  // 一张方法卡都还没有：整块只放一句说明，搜索框和空的详情栏都没有意义
  if (!searching && !loading && !error && cards.length === 0) {
    return (
      <div style={{ margin: 'auto', padding: 24 }}>
        <EmptyState
          icon="layers"
          title={tr('还没有整理出方法', 'No methods yet')}
          desc={tr(
            '有全文的论文会整理出目标、做法和数据集；这个文献库还没有整理过。',
            'Papers with full text get their goal, approach and datasets drawn out. None have been yet.',
          )}
          action={<ExtractFromFullText libraryId={libraryId} />}
        />
      </div>
    );
  }

  return (
    <div className={'split lib-split' + (selected ? ' has-selection' : '')}>
      <div className="split-list">
        <div className="kn-tools">
          <form
            className="kn-search"
            onSubmit={(e) => {
              e.preventDefault();
              submit();
            }}
          >
            <input
              className="input"
              type="search"
              value={input}
              aria-label={tr('按目标找方法', 'Find methods by goal')}
              placeholder={tr('按目标找，例如 降低长文本推理的显存', 'Find by goal, e.g. less memory for long inputs')}
              onChange={(e) => {
                setInput(e.target.value);
                if (!e.target.value.trim()) setQuery('');
              }}
            />
          </form>
          <div className="pl-quiet">
            <KnQuietTabs<MethodSearchMode>
              label={tr('找法', 'Match')}
              options={[
                { v: 'same_purpose', label: tr('相似做法', 'Similar approaches') },
                { v: 'different_mechanism', label: tr('不同思路', 'Other approaches') },
              ]}
              value={mode}
              onChange={(m) => {
                setMode(m);
                if (input.trim()) setQuery(input.trim());
              }}
            />
          </div>
          <div className="kn-tools-note">
            {mode === 'same_purpose'
              ? tr('目标相近、做法也相近的排在前面', 'Same goal, similar approach first')
              : tr('目标相近、但换了做法的排在前面', 'Same goal, different approach first')}
            {searching && searchQuery.data?.mode_used === 'keyword' && tr('；按意思搜暂不可用，已按字面搜', '; meaning search is unavailable, so exact words were used')}
          </div>
        </div>

        <div className="kn-list scroll" data-testid="methods-list">
          {loading ? (
            <LoadingState rows={5} />
          ) : error ? (
            <EmptyState
              compact
              icon="x"
              title={tr('无法加载方法', 'Couldn’t load methods')}
              desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
            />
          ) : cards.length === 0 ? (
            <EmptyState
              compact
              icon="layers"
              title={searching ? tr('没有匹配的方法', 'No matching methods') : tr('还没有整理出方法', 'No methods yet')}
              desc={
                searching
                  ? tr('试试换一种说法。', 'Try describing it differently.')
                  : tr(
                      '有全文的论文会整理出目标、做法和数据集；这个文献库还没有整理过。',
                      'Papers with full text get their goal, approach and datasets drawn out. None have been yet.',
                    )
              }
            />
          ) : (
            cards.map((card) => (
              <PaperRow
                key={card.paper_id}
                title={card.title}
                meta={[
                  searching && typeof card.similarity === 'number'
                    ? tr(`相近度 ${card.similarity.toFixed(2)}`, `Similarity ${card.similarity.toFixed(2)}`)
                    : null,
                  card.dataset.length ? card.dataset.slice(0, 2).join(tr('、', ', ')) : null,
                ]}
                summary={card.purpose}
                active={card.paper_id === selectedId}
                onClick={() => setSelectedId(card.paper_id)}
                testId="method-row"
              />
            ))
          )}
        </div>
        {cards.length > 0 && (
          <div className="pl-foot">
            <span>
              {searching
                ? tr(`${cards.length} 篇符合`, `${cards.length} ${cards.length === 1 ? 'match' : 'matches'}`)
                : tr(`共 ${cards.length} 篇`, `${cards.length} ${cards.length === 1 ? 'paper' : 'papers'}`)}
            </span>
          </div>
        )}
      </div>

      <div className="split-detail">
        {selected ? (
          <MethodDetail card={selected} searching={searching} onOpenPaper={onOpenPaper} onBack={() => setSelectedId(null)} />
        ) : (
          <div className="empty" style={{ margin: 'auto' }}>
            {cards.length ? tr('从列表中选择一篇', 'Select a paper from the list') : ''}
          </div>
        )}
      </div>
    </div>
  );
}
