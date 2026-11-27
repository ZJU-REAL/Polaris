import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { SpeechPlayer } from '../../components/ui/SpeechPlayer';
import { toast } from '../../components/ui/Toast';
import { api, ApiError, type LibraryDigestCounts } from '../../lib/api';
import { errorText } from '../../lib/errors';
import { tr } from '../../lib/i18n';
import { Markdown } from '../../lib/markdown';
import { useIsCompact } from '../../lib/useBreakpoint';
import { PaperDetailTabs } from '../shared/PaperDetail';
import { PaperRow } from '../shared/PaperRow';
import { KnBack, KnInlineLink } from './knowledgeParts';

type DigestView = 'brief' | 'trends';

export interface DailyDigestTabProps {
  libraryId: string;
  onOpenPaper: (paperId: string) => void;
  onWikiLink: (name: string) => void;
  ingestRunning?: boolean;
  hasWatermark?: boolean;
}

/** 「11 月 27 日」/「Nov 27」；不是今年的带上年份。 */
function displayDate(value: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(value);
  if (!m) return value;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const thisYear = new Date().getFullYear() === y;
  const en = new Date(Date.UTC(y, mo - 1, d)).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(thisYear ? {} : { year: 'numeric' }),
    timeZone: 'UTC',
  });
  return tr(thisYear ? `${mo} 月 ${d} 日` : `${y} 年 ${mo} 月 ${d} 日`, en);
}

function normalizeCounts(counts: Partial<LibraryDigestCounts> | undefined): LibraryDigestCounts {
  return {
    source_fetched: counts?.source_fetched ?? 0,
    prescreened: counts?.prescreened ?? 0,
    inserted: counts?.inserted ?? 0,
    kept: counts?.kept ?? 0,
    excluded: counts?.excluded ?? 0,
    compiled: counts?.compiled ?? 0,
  };
}

/** 文献库每日简报：左边按天一行，右边那天的简报 / 近期趋势（和论文同一套列表 + 详情）。 */
export function DailyDigestTab({
  libraryId,
  onOpenPaper,
  onWikiLink,
  ingestRunning = false,
  hasWatermark = false,
}: DailyDigestTabProps) {
  const compact = useIsCompact();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [view, setView] = useState<DigestView>('brief');

  const generateMutation = useMutation({
    mutationFn: () => api.generateLibraryDigest(libraryId),
    onSuccess: (result) => {
      toast(
        result.strategy === 'digest_only'
          ? tr(
              `正在用今天的 ${result.paper_count} 篇新论文生成简报`,
              `Generating the digest from today’s ${result.paper_count} new papers`,
            )
          : tr(
              '正在找新论文，找完写简报',
              'Looking for new papers. The digest follows.',
            ),
        'ok',
      );
      void queryClient.invalidateQueries({ queryKey: ['ingest-state', libraryId] });
      void queryClient.invalidateQueries({ queryKey: ['library-digests', libraryId] });
      navigate(`/voyages/${result.voyage_id}`);
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        toast(
          tr(
            '已有任务在运行，完成后会生成简报',
            'A task is already running. The digest follows when it’s done.',
          ),
          'info',
        );
        void queryClient.invalidateQueries({ queryKey: ['ingest-state', libraryId] });
        return;
      }
      toast(`${tr('无法生成简报：', 'Couldn’t generate the digest: ')}${errorText(error)}`, 'error');
    },
  });

  const listQuery = useQuery({
    queryKey: ['library-digests', libraryId],
    queryFn: () => api.listLibraryDigests(libraryId, 60),
    retry: false,
  });

  useEffect(() => {
    const rows = listQuery.data ?? [];
    if (!rows.length) {
      setSelectedId(null);
      return;
    }
    // 宽屏默认打开最近一份；窄屏先给列表
    if (selectedId && !rows.some((row) => row.id === selectedId)) setSelectedId(null);
    else if (!selectedId && !compact) setSelectedId(rows[0]?.id ?? null);
  }, [listQuery.data, selectedId, compact]);

  const detailQuery = useQuery({
    queryKey: ['library-digest', libraryId, selectedId],
    queryFn: () => api.getLibraryDigest(libraryId, selectedId ?? ''),
    enabled: !!selectedId,
    retry: false,
  });

  const detail = detailQuery.data;
  const counts = useMemo(() => normalizeCounts(detail?.counts), [detail?.counts]);
  const paperTitles = useMemo(
    () => new Map((detail?.paper_insights ?? []).map((paper) => [paper.paper_id, paper.title])),
    [detail?.paper_insights],
  );

  const generateButton = (cls: string) => (
    <button
      type="button"
      className={cls}
      disabled={ingestRunning || generateMutation.isPending || !hasWatermark}
      title={
        hasWatermark
          ? tr('用今天的新论文生成，没有就先找新论文', 'Uses today’s new papers, looking for new ones first if there are none')
          : tr('文献库第一次建好后才能生成', 'Available once the library has been built')
      }
      data-testid="digest-generate"
      onClick={() => generateMutation.mutate()}
    >
      {generateMutation.isPending
        ? tr('启动中…', 'Starting…')
        : ingestRunning
          ? tr('有任务在运行', 'A task is running')
          : tr('生成今天的简报', 'Generate today’s digest')}
    </button>
  );

  if (listQuery.isLoading) return <LoadingState rows={4} />;
  if (listQuery.isError) {
    return (
      <EmptyState
        icon="x"
        title={tr('无法加载每日简报', 'Couldn’t load daily digests')}
        desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
        action={
          <button className="btn btn-soft sm" onClick={() => void listQuery.refetch()}>
            {tr('重试', 'Retry')}
          </button>
        }
      />
    );
  }
  if (!listQuery.data?.length) {
    return (
      <div style={{ margin: 'auto', padding: 24 }}>
        <EmptyState
        icon="file"
        title={tr('还没有每日简报', 'No daily digest yet')}
        desc={
          hasWatermark
            ? tr('简报讲当天新加入的论文：加了哪些、为什么。', 'A digest covers the papers added that day and why.')
            : tr('文献库第一次建好后，每次找到新论文都会写一份。', 'Once the library is built, each batch of new papers gets one.')
        }
        action={hasWatermark ? generateButton('btn btn-soft sm') : undefined}
        />
      </div>
    );
  }

  const countLine = (c: LibraryDigestCounts) =>
    tr(
      `新加入 ${c.kept} 篇，排除 ${c.excluded} 篇（共查看 ${c.source_fetched} 篇）${c.compiled ? `，${c.compiled} 篇已生成解读` : ''}`,
      `${c.kept} added, ${c.excluded} left out (${c.source_fetched} looked at)${c.compiled ? `, ${c.compiled} summarized` : ''}`,
    );
  const body = detail ? (view === 'brief' ? detail.content : detail.trend_content ?? '') : '';

  return (
    <div className={'split lib-split' + (selectedId ? ' has-selection' : '')}>
      <div className="split-list">
        <div className="kn-list scroll" data-testid="digest-list">
          {listQuery.data.map((row) => (
            <PaperRow
              key={row.id}
              title={displayDate(row.report_date)}
              meta={[
                tr(`新加入 ${row.counts.kept ?? 0} 篇`, `${row.counts.kept ?? 0} added`),
                tr(`排除 ${row.counts.excluded ?? 0} 篇`, `${row.counts.excluded ?? 0} left out`),
                row.source === 'obsidian' ? tr('从 Obsidian 导入', 'From Obsidian') : null,
              ]}
              summary={row.summary}
              active={row.id === selectedId}
              onClick={() => {
                setSelectedId(row.id);
                setView('brief');
              }}
              testId="digest-row"
            />
          ))}
        </div>
        <div className="pl-foot">
          <span>{tr(`共 ${listQuery.data.length} 份`, `${listQuery.data.length} ${listQuery.data.length === 1 ? 'digest' : 'digests'}`)}</span>
          <span style={{ marginLeft: 'auto' }}>{generateButton('btn btn-plain xs')}</span>
        </div>
      </div>

      <div className="split-detail">
        {!selectedId ? (
          <div className="empty" style={{ margin: 'auto' }}>{tr('从列表中选择一天', 'Select a day from the list')}</div>
        ) : detailQuery.isLoading ? (
          <LoadingState rows={5} />
        ) : detailQuery.isError || !detail ? (
          <EmptyState
            compact
            icon="x"
            title={tr('无法打开这份简报', 'Couldn’t open this digest')}
            action={
              <button className="btn btn-soft sm" onClick={() => void detailQuery.refetch()}>
                {tr('重试', 'Retry')}
              </button>
            }
          />
        ) : (
          <div className="scroll fadeup pd-pane" key={detail.id} data-testid="digest-detail">
            <KnBack onBack={() => setSelectedId(null)} />
            <div className="pd-kicker">
              {detail.source === 'obsidian' ? tr('每日简报 · 从 Obsidian 导入', 'Daily digest · from Obsidian') : tr('每日简报', 'Daily digest')}
            </div>
            <h1 className="pd-title">{displayDate(detail.report_date)}</h1>
            <div className="pd-fact-note" style={{ fontSize: 'var(--fs-body)', color: 'var(--text-2)' }} data-testid="digest-counts">
              {countLine(counts)}
            </div>
            {detail.source_diagnostics.status === 'warning' && (detail.source_diagnostics.messages ?? []).length > 0 && (
              <p className="kn-note is-warn">{(detail.source_diagnostics.messages ?? []).join(' ')}</p>
            )}
            <PaperDetailTabs<DigestView>
              tabs={[
                { key: 'brief', label: tr('简报', 'Digest') },
                { key: 'trends', label: tr('近期趋势', 'Recent trends') },
              ]}
              value={view}
              onChange={setView}
            />
            {body ? (
              <div className="pd-prose">
                <div className="pd-byline">
                  <span>{tr('AI 生成', 'AI-generated')}</span>
                  <SpeechPlayer compact context="digest" text={body} />
                </div>
                <Markdown
                  source={body}
                  onWikiLink={onWikiLink}
                  renderPaperRef={(paperId) => (
                    <KnInlineLink onOpen={() => onOpenPaper(paperId)}>
                      {paperTitles.get(paperId) ?? tr('这篇论文', 'this paper')}
                    </KnInlineLink>
                  )}
                />
              </div>
            ) : (
              <p className="kn-note">
                {view === 'trends'
                  ? tr('这一天没有记下趋势。之后每次找到新论文都会记。', 'No trends were recorded that day. Each new batch records them.')
                  : tr('这份简报是空的。', 'This digest is empty.')}
              </p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
