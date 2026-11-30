import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { api, type GapKind, type LibraryGapEntry, type LibraryGapPair } from '../../lib/api';
import { tr } from '../../lib/i18n';
import { useIsCompact } from '../../lib/useBreakpoint';
import { PaperRow } from '../shared/PaperRow';
import { ExtractFromFullText } from './ExtractFromFullText';
import { KnBack, KnInlineLink, KnQuietTabs } from './knowledgeParts';

/* ============================================================
   研究缺口台账（#665）：库内论文里「别人还没解决的问题 / 相互矛盾的
   结论 / 失败的尝试」。左边一条一行（按种类筛），右边这条的陈述、逐字原文
   和出处。疑似矛盾对是启发式匹配（共享概念词 + 一侧否定措辞），单独一个
   筛选，详情里并排两方原文，明说只是按用词配对。
   ============================================================ */

const KIND_META: Record<GapKind, { zh: string; en: string }> = {
  gap: { zh: '未解决的问题', en: 'Open problem' },
  contradiction: { zh: '矛盾的结论', en: 'Contradiction' },
  uncertainty: { zh: '尚不确定', en: 'Uncertain' },
  negative_result: { zh: '失败的尝试', en: 'Negative result' },
  limitation: { zh: '局限', en: 'Limitation' },
};

const KIND_FILTERS: (GapKind | 'all')[] = [
  'all',
  'gap',
  'contradiction',
  'negative_result',
  'uncertainty',
  'limitation',
];

type GapFilter = GapKind | 'all' | 'pairs';

/** 一条的详情块：陈述、原文、出处。 */
function GapBlock({ entry, onOpenPaper, big }: { entry: LibraryGapEntry; onOpenPaper: (id: string) => void; big?: boolean }) {
  const meta = KIND_META[entry.kind];
  return (
    <>
      {big ? (
        <h1 className="kn-statement">{entry.statement}</h1>
      ) : (
        <p className="kn-statement" style={{ fontSize: 'var(--fs-title)' }}>{entry.statement}</p>
      )}
      {/* 原文摘录：AI 归纳可疑时，读者靠这段核对出处 */}
      {entry.source_span && <blockquote className="kn-quote">{entry.source_span}</blockquote>}
      <div className="kn-source">
        {!big && meta && <>{tr(meta.zh, meta.en)} · </>}
        {tr('出自 ', 'From ')}
        <KnInlineLink onOpen={() => onOpenPaper(entry.paper_id)}>{entry.paper_title}</KnInlineLink>
        {entry.year != null && ` · ${entry.year}`}
      </div>
    </>
  );
}

function entryKey(e: LibraryGapEntry): string {
  return `${e.paper_id}:${e.kind}:${e.statement.slice(0, 60)}`;
}

export function GapsTab({
  libraryId,
  onOpenPaper,
}: {
  libraryId: string;
  onOpenPaper: (id: string) => void;
}) {
  const [filter, setFilter] = useState<GapFilter>('all');
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const compact = useIsCompact();

  // 一次拿全部，再在本地按种类筛：筛选的数字要一直看得见
  const { data, isLoading, isError } = useQuery({
    queryKey: ['library-gaps', libraryId, 'all'],
    queryFn: () => api.getLibraryGaps(libraryId, {}),
    retry: false,
  });

  const all = useMemo(() => data?.entries ?? [], [data]);
  const pairs = useMemo(() => data?.pairs ?? [], [data]);
  const counts = useMemo(() => {
    const m = new Map<GapKind, number>();
    for (const e of all) m.set(e.kind, (m.get(e.kind) ?? 0) + 1);
    return m;
  }, [all]);

  type Item = { key: string; entry?: LibraryGapEntry; pair?: LibraryGapPair };
  const items: Item[] = useMemo(() => {
    if (filter === 'pairs') return pairs.map((p, i) => ({ key: `pair-${i}`, pair: p }));
    return all.filter((e) => filter === 'all' || e.kind === filter).map((e) => ({ key: entryKey(e), entry: e }));
  }, [filter, all, pairs]);

  useEffect(() => {
    if (compact || items.length === 0) return;
    if (!selectedKey || !items.some((it) => it.key === selectedKey)) setSelectedKey(items[0]!.key);
  }, [compact, items, selectedKey]);

  const selected = items.find((it) => it.key === selectedKey) ?? null;

  const options: { v: GapFilter; label: string; count?: number }[] = [
    { v: 'all', label: tr('全部', 'All'), count: all.length || undefined },
    ...KIND_FILTERS.filter((k): k is GapKind => k !== 'all' && (counts.get(k as GapKind) ?? 0) > 0).map((k) => ({
      v: k as GapFilter,
      label: tr(KIND_META[k].zh, KIND_META[k].en),
      count: counts.get(k),
    })),
    ...(pairs.length ? [{ v: 'pairs' as GapFilter, label: tr('可能互相矛盾', 'May conflict'), count: pairs.length }] : []),
  ];

  if (!isLoading && !isError && all.length === 0) {
    return (
      <div style={{ margin: 'auto', padding: 24 }}>
        <EmptyState
          icon="bulb"
          title={tr('还没有整理出研究缺口', 'No open questions yet')}
          desc={tr(
            '有全文的论文会整理出没解决的问题和失败的尝试；这个文献库还没有整理过。',
            'Papers with full text get their unsolved problems and failed attempts drawn out. None have been yet.',
          )}
          action={<ExtractFromFullText libraryId={libraryId} />}
        />
      </div>
    );
  }

  return (
    <div className={'split lib-split' + (selected ? ' has-selection' : '')}>
      <div className="split-list">
        {all.length > 0 && (
          <div className="kn-tools" style={{ paddingTop: 8 }}>
            <div className="pl-quiet" style={{ marginTop: 0 }}>
              <KnQuietTabs label={tr('种类', 'Kind')} options={options} value={filter} onChange={setFilter} />
            </div>
          </div>
        )}
        <div className="kn-list scroll" data-testid="gaps-list">
          {isLoading ? (
            <LoadingState rows={5} />
          ) : isError ? (
            <EmptyState
              compact
              icon="x"
              title={tr('无法加载研究缺口', 'Couldn’t load open questions')}
              desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
            />
          ) : all.length === 0 ? (
            <EmptyState
              compact
              icon="bulb"
              title={tr('还没有整理出研究缺口', 'No open questions yet')}
              desc={tr(
                '有全文的论文会整理出没解决的问题和失败的尝试；这个文献库还没有整理过。',
                'Papers with full text get their unsolved problems and failed attempts drawn out. None have been yet.',
              )}
            />
          ) : (
            items.map((it) =>
              it.pair ? (
                <PaperRow
                  key={it.key}
                  title={`${it.pair.a.statement}`}
                  meta={[tr('可能互相矛盾', 'May conflict'), it.pair.shared_terms.slice(0, 3).join(' / ')]}
                  summary={it.pair.b.statement}
                  summaryLines={2}
                  active={it.key === selectedKey}
                  onClick={() => setSelectedKey(it.key)}
                  testId="gap-row"
                />
              ) : (
                <PaperRow
                  key={it.key}
                  title={it.entry!.statement}
                  meta={[
                    KIND_META[it.entry!.kind] ? tr(KIND_META[it.entry!.kind].zh, KIND_META[it.entry!.kind].en) : null,
                    it.entry!.paper_title,
                    it.entry!.year,
                  ]}
                  active={it.key === selectedKey}
                  onClick={() => setSelectedKey(it.key)}
                  testId="gap-row"
                />
              ),
            )
          )}
        </div>
      </div>

      <div className="split-detail">
        {selected?.entry ? (
          <div className="scroll fadeup pd-pane" key={selected.key} data-testid="gap-detail">
            <KnBack onBack={() => setSelectedKey(null)} />
            <div className="pd-kicker">{KIND_META[selected.entry.kind] ? tr(KIND_META[selected.entry.kind].zh, KIND_META[selected.entry.kind].en) : ''}</div>
            <GapBlock entry={selected.entry} onOpenPaper={onOpenPaper} big />
            <p className="kn-note">{tr('由 AI 从论文全文整理，引号里是原文。', 'Drawn from the full text by AI; the quote is the paper’s own words.')}</p>
          </div>
        ) : selected?.pair ? (
          <div className="scroll fadeup pd-pane" key={selected.key} data-testid="gap-pair">
            <KnBack onBack={() => setSelectedKey(null)} />
            <div className="pd-kicker">{tr('可能互相矛盾', 'May conflict')}</div>
            <p className="kn-note" style={{ marginTop: 6 }}>
              {tr(
                `这两条都提到「${selected.pair.shared_terms.join('、')}」，说法相反。只是按用词配对，请对照原文判断。`,
                `Both mention “${selected.pair.shared_terms.join(', ')}” and point opposite ways. Paired by wording only; read both quotes to judge.`,
              )}
            </p>
            <div className="kn-pair-side" style={{ marginTop: 18 }}>
              <div className="kn-pair-label">{tr('一方', 'One side')}</div>
              <GapBlock entry={selected.pair.a} onOpenPaper={onOpenPaper} />
            </div>
            <div className="kn-pair-side">
              <div className="kn-pair-label">{tr('另一方', 'The other')}</div>
              <GapBlock entry={selected.pair.b} onOpenPaper={onOpenPaper} />
            </div>
          </div>
        ) : (
          <div className="empty" style={{ margin: 'auto' }}>
            {items.length ? tr('从列表中选择一条', 'Select an item from the list') : ''}
          </div>
        )}
      </div>
    </div>
  );
}
