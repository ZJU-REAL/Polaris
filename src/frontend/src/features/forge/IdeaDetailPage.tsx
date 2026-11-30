import { useCallback, useMemo, useState, type ReactNode } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ConfirmModal } from '../../components/ui/ConfirmModal';
import { DotsMenu, type DotsMenuItem } from '../../components/ui/DotsMenu';
import { ErrorState, LoadingState } from '../../components/ui/EmptyState';
import { Timeline, TimelineItem } from '../../components/ui/Timeline';
import { toast } from '../../components/ui/Toast';
import { fmtTime } from '../../lib/format';
import {
  api,
  type IdeaDetail,
  type IdeaEvidence,
  type IdeaGoal,
  type ReviewMessageRead,
  type ReviewSessionRead,
} from '../../lib/api';
import { errorText } from '../../lib/errors';
import { tr } from '../../lib/i18n';
import { topicPath, useProject, useSyncTopic } from '../../app/project';
import { DiscussionPanel } from '../review/DiscussionPanel';
import { DiscussionBubble } from '../review/messages';
import { researchKeys } from '../deepresearch/hooks';
import { IdeaComparisons, matchInfo } from './IdeaComparisons';
import { researchTypeLabel, SCORE_DIMS } from './ideaShared';
import { ClaimList, IdeaOutline, PlanSections, useBodySections, type OutlineItem } from './IdeaBody';
import { humanizeFieldNames, tidyProposalSections } from './ideaText';
import {
  groupEvidence,
  localizeHeadings,
  originKind,
  originSentence,
  overallScore,
  rankIdeas,
  standingText,
  splitUnsupportedSection,
  unsupportedOf,
} from './ideaView';
import '../voyages/task.css';
import './ideas.css';

/* ============================================================
   /ideas/:id —— 一个想法，从上往下读：

     它主张什么（标题 + 一段话）→ 现在能对它做什么（选定 / 开始实验 / 展开为研究方案）
     → 为什么可能成立（文献依据，按支持 / 反对分组，点论文就能读）
     → 哪些地方还没有依据 → 打算怎么做（方法与实验）→ 评分 → 和别的想法比的结果 → 讨论。

   以前是两栏卡片：正文在左，评分条、依据、来源论文、操作挤在右栏，
   辩论记录要跳去另一页。
   ============================================================ */

/** goal JSON 由模型写，列表字段可能是单个字符串——统一成列表。 */
function asList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map((x) => (typeof x === 'string' ? x : JSON.stringify(x)));
  if (typeof v === 'string' && v.trim()) return [v];
  return [];
}

function Section({ title, note, aside, children, id }: { title: string; note?: ReactNode; aside?: ReactNode; children: ReactNode; id?: string }) {
  return (
    <section className="idea-sec" id={id} data-sec={id}>
      <div className="idea-sec-head">
        <h2 className="idea-sec-title">{title}</h2>
        {note && <span className="idea-sec-note">{note}</span>}
        {aside && <span className="idea-sec-aside">{aside}</span>}
      </div>
      {children}
    </section>
  );
}

/* ---------------- 文献依据 ---------------- */

function EvidenceSection({ idea }: { idea: IdeaDetail }) {
  const grouped = groupEvidence(idea.evidence);
  // 趋势信号不是论文对论断的表态（没有立场）：单独一组，不算「支持」
  const isLead = (e: IdeaEvidence) => e.source === 'signal' && !e.stance;
  const support = grouped.support.filter((e) => !isLead(e));
  const leads = grouped.support.filter(isLead);
  const refute = grouped.refute;
  const contrast = grouped.contrast;
  const [allParents, setAllParents] = useState(false);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const cited = new Set((idea.evidence ?? []).map((e) => e.paper_id).filter(Boolean));
  const parents = idea.parent_papers.filter((p) => !cited.has(p.id));
  const shownParents = allParents ? parents : parents.slice(0, 5);
  const stanced = support.length + refute.length + contrast.length;
  const total = stanced + leads.length;
  // 研究方案一次引十几篇：每组先列 4 条，其余点开
  const cap = idea.depth === 'proposal' ? 4 : Infinity;

  const group = (key: string, label: string, tone: string, list: IdeaEvidence[]) => {
    if (list.length === 0) return null;
    const all = expanded.has(key) || list.length <= cap + 1;
    return (
      <div className="idea-ev-group" data-ev-group={key}>
        <div className="idea-ev-label">
          {tone && <span className={'task-dot ' + tone} />}
          {label}
          <span className="idea-sec-note">{tr(`${list.length} 篇`, list.length === 1 ? '1 paper' : `${list.length} papers`)}</span>
        </div>
        <ClaimList list={all ? list : list.slice(0, cap)} />
        {!all && (
          <button type="button" className="step-toggle" onClick={() => setExpanded((old) => new Set(old).add(key))}>
            {tr(`显示其余 ${list.length - cap} 篇`, `Show the other ${list.length - cap}`)}
          </button>
        )}
      </div>
    );
  };

  return (
    <Section id="evidence" title={tr('文献依据', 'Evidence')} note={stanced > 0 ? tr('每条是一句论断，下面是支持或反对它的论文和原文。', 'Each item is a claim, then the papers for or against it with the passage.') : undefined}>
      {group('support', tr('支持', 'Supporting'), 'is-ok', support)}
      {group('refute', tr('反对', 'Against'), 'is-err', refute)}
      {group('contrast', tr('用来对照', 'For comparison'), '', contrast)}
      {group('leads', tr('提出它的线索', 'What prompted it'), '', leads)}
      {total === 0 && parents.length === 0 && <div className="idea-empty">{tr('这个想法没有记录文献依据。', 'No evidence from the papers is recorded for this idea.')}</div>}
      {parents.length > 0 && (
        <div className="idea-ev-group">
          <div className="idea-ev-label">
            {total > 0 ? tr('还参考了', 'Also drew on') : tr('提出时参考的论文', 'Papers it was drawn from')}
            <span className="idea-sec-note">{parents.length}</span>
          </div>
          {total === 0 && (
            <div className="idea-sec-note" style={{ marginBottom: 6 }}>
              {tr('快速生成的想法只记录参考了哪些论文，没有逐条核对论断。', 'Quick ideas only record which papers they drew on; the claims weren’t checked one by one.')}
            </div>
          )}
          <ul className="idea-plain-list">
            {shownParents.map((p) => (
              <li key={p.id}>
                <Link to={`/papers/${p.id}/read`}>{p.title}</Link>
              </li>
            ))}
          </ul>
          {parents.length > 5 && (
            <button type="button" className="step-toggle" onClick={() => setAllParents((v) => !v)}>
              {allParents ? tr('收起', 'Show fewer') : tr(`显示全部 ${parents.length} 篇`, `Show all ${parents.length}`)}
            </button>
          )}
        </div>
      )}
    </Section>
  );
}

/* ---------------- 研究目标（研究方案才有） ---------------- */

function GoalSection({ goal }: { goal: IdeaGoal }) {
  const [showSmoke, setShowSmoke] = useState(false);
  // 先给问题、任务和目标；范围、成功标准、概念、资源这些查证时才看，点开再读
  const [showRest, setShowRest] = useState(false);
  const res = goal.resources_needed;
  const scopeObj = goal.scope && typeof goal.scope === 'object' ? goal.scope : undefined;
  const scopeText = typeof goal.scope === 'string' ? goal.scope : null;
  const inScope = asList(scopeObj?.in_scope);
  const outScope = asList(scopeObj?.out_of_scope);
  const objectives = asList(goal.objectives);
  const success = asList(goal.success_criteria);
  const concepts = asList(goal.key_concepts);
  const data = asList(res?.data);
  const resources = [
    res?.compute ? tr(`算力：${res.compute}`, `Compute: ${res.compute}`) : null,
    data.length > 0 ? tr(`数据：${data.join('、')}`, `Data: ${data.join(', ')}`) : null,
    res?.time_weeks != null ? tr(`约 ${res.time_weeks} 周`, `About ${res.time_weeks} weeks`) : null,
  ].filter((x): x is string => !!x);
  const hasRest = !!scopeText || inScope.length > 0 || outScope.length > 0 || success.length > 0 || concepts.length > 0 || resources.length > 0;
  const row = (label: string, body: ReactNode) => (
    <>
      <dt>{label}</dt>
      <dd>{body}</dd>
    </>
  );
  const list = (items: string[]) => (
    <ul>
      {items.map((s, i) => (
        <li key={i}>{s}</li>
      ))}
    </ul>
  );
  return (
    <Section id="goal" title={tr('研究目标', 'Research goal')} note={goal.research_type ? researchTypeLabel(goal.research_type) : undefined}>
      <dl className="idea-goal">
        {goal.question && row(tr('核心问题', 'Core question'), goal.question)}
        {goal.task && row(tr('研究任务', 'Task'), goal.task)}
        {objectives.length > 0 && row(tr('具体目标', 'Objectives'), list(objectives))}
        {showRest && scopeText && row(tr('研究范围', 'Scope'), scopeText)}
        {showRest && (inScope.length > 0 || outScope.length > 0) &&
          row(
            tr('研究范围', 'Scope'),
            <>
              {inScope.length > 0 && (
                <>
                  <div className="idea-goal-sub">{tr('做什么', 'In scope')}</div>
                  {list(inScope)}
                </>
              )}
              {outScope.length > 0 && (
                <>
                  <div className="idea-goal-sub">{tr('不做什么', 'Out of scope')}</div>
                  {list(outScope)}
                </>
              )}
            </>,
          )}
        {showRest && success.length > 0 && row(tr('成功标准', 'Success criteria'), list(success))}
        {showRest && concepts.length > 0 && row(tr('关键概念', 'Key concepts'), concepts.join(tr('、', ', ')))}
        {showRest && resources.length > 0 && row(tr('资源需求', 'Resources'), resources.join(tr('；', '; ')))}
      </dl>
      {/* 两个展开放在同一行，中间留空（以前紧挨着读成一句话） */}
      <div className="idea-goal-more">
        {hasRest && (
          <button type="button" className="step-toggle" aria-expanded={showRest} onClick={() => setShowRest((v) => !v)} data-testid="goal-more">
            {showRest ? tr('收起范围和标准', 'Hide scope and criteria') : tr('范围、成功标准和所需资源', 'Scope, success criteria and resources')}
          </button>
        )}
        {goal.smoke_plan && Object.keys(goal.smoke_plan).length > 0 && (
          <button type="button" className="step-toggle" aria-expanded={showSmoke} onClick={() => setShowSmoke((v) => !v)}>
            {showSmoke ? tr('收起快速验证实验', 'Hide the quick validation plan') : tr('快速验证实验（1–3 天见结果）', 'Quick validation plan (results in 1–3 days)')}
          </button>
        )}
      </div>
      {goal.smoke_plan && Object.keys(goal.smoke_plan).length > 0 && (
        <>
          {showSmoke && <SmokePlan plan={goal.smoke_plan as Record<string, unknown>} />}
        </>
      )}
    </Section>
  );
}

/** 快速验证实验：目的 / 步骤 / 看什么 / 什么结果算可行 / 大约多久。认不出的字段原样列出（不再整块打印 JSON）。 */
function SmokePlan({ plan }: { plan: Record<string, unknown> }) {
  const text = (v: unknown) => (typeof v === 'string' ? v : typeof v === 'number' ? String(v) : null);
  const steps = Array.isArray(plan.steps) ? plan.steps.filter((x): x is string => typeof x === 'string') : [];
  const known = new Set(['goal', 'steps', 'metric', 'expected_signal', 'est_hours']);
  const rest = Object.entries(plan).filter(([k, v]) => !known.has(k) && text(v));
  const hours = typeof plan.est_hours === 'number' ? plan.est_hours : null;
  return (
    <dl className="idea-goal" style={{ marginTop: 8 }} data-testid="smoke-plan">
      {text(plan.goal) && (<><dt>{tr('想先确认什么', 'What it checks')}</dt><dd>{text(plan.goal)}</dd></>)}
      {steps.length > 0 && (
        <>
          <dt>{tr('步骤', 'Steps')}</dt>
          <dd>
            <ol>
              {steps.map((x, i) => (
                <li key={i}>{x}</li>
              ))}
            </ol>
          </dd>
        </>
      )}
      {text(plan.metric) && (<><dt>{tr('看什么', 'What to measure')}</dt><dd>{text(plan.metric)}</dd></>)}
      {text(plan.expected_signal) && (<><dt>{tr('什么结果算可行', 'What counts as promising')}</dt><dd>{text(plan.expected_signal)}</dd></>)}
      {hours !== null && (<><dt>{tr('大约多久', 'Roughly how long')}</dt><dd>{tr(`约 ${hours} 小时`, `About ${hours} hours`)}</dd></>)}
      {rest.map(([k, v]) => (
        <span key={k} style={{ display: 'contents' }}>
          <dt>{k}</dt>
          <dd>{text(v)}</dd>
        </span>
      ))}
    </dl>
  );
}

/* ---------------- 写研究方案时的评审与修订（只读） ---------------- */

function roundInfoOf(payload: Record<string, unknown> | null, round: number): { scores: string | null; summary: string | null } {
  const empty = { scores: null, summary: null };
  const roundsRaw = payload?.rounds;
  if (!Array.isArray(roundsRaw)) return empty;
  const item = roundsRaw.find((r) => r && typeof r === 'object' && Number((r as Record<string, unknown>).round) === round) as Record<string, unknown> | undefined;
  if (!item) return empty;
  const summaryRaw = item.revision_summary ?? item.summary;
  const summary = typeof summaryRaw === 'string' && summaryRaw.trim() !== '' ? summaryRaw : null;
  const scoresRec = item.scores && typeof item.scores === 'object' ? (item.scores as Record<string, unknown>) : null;
  const scores = scoresRec
    ? SCORE_DIMS.filter((d) => typeof scoresRec[d.key] === 'number')
        .map((d) => `${tr(d.zh, d.en)} ${(scoresRec[d.key] as number).toFixed(1)}`)
        .join(' · ') || null
    : null;
  return { scores, summary };
}

function RevisionSessionBlock({ session }: { session: ReviewSessionRead }) {
  const messagesQuery = useQuery({
    queryKey: ['session-messages', session.id],
    queryFn: () => api.listSessionMessages(session.id),
    retry: false,
  });
  const messages = messagesQuery.data ?? [];
  const rounds = useMemo(() => {
    const map = new Map<number, ReviewMessageRead[]>();
    for (const m of messages) {
      const r = m.round ?? 0;
      if (!map.has(r)) map.set(r, []);
      map.get(r)!.push(m);
    }
    return [...map.entries()].sort((a, b) => a[0] - b[0]);
  }, [messages]);

  if (messagesQuery.isLoading) return <LoadingState compact rows={2} />;
  if (rounds.length === 0) return <div className="idea-empty">{tr('还没有评审意见', 'No review comments yet')}</div>;
  return (
    <Timeline>
      {rounds.map(([round, msgs], i) => {
        const info = roundInfoOf(session.payload, round);
        return (
          <TimelineItem key={round} marker={String(round > 0 ? round : i + 1)} markerBg="var(--surface-3)" markerColor="var(--text-2)" last={i === rounds.length - 1}>
            <div className="row gap8" style={{ marginBottom: 8, flexWrap: 'wrap' }}>
              <span style={{ fontSize: 13, fontWeight: 600 }}>{tr(`第 ${round > 0 ? round : i + 1} 轮评审`, `Review round ${round > 0 ? round : i + 1}`)}</span>
              {info.scores && <span style={{ fontSize: 12, color: 'var(--text-3)' }}>{info.scores}</span>}
            </div>
            {msgs.map((m) => (
              <DiscussionBubble key={m.id} msg={m} />
            ))}
            {info.summary && (
              <div style={{ fontSize: 12, color: 'var(--text-2)', lineHeight: 1.55 }}>
                <b style={{ color: 'var(--text)', fontWeight: 500 }}>{tr('这一轮改了什么：', 'What changed: ')}</b>
                {info.summary}
              </div>
            )}
          </TimelineItem>
        );
      })}
    </Timeline>
  );
}

/* ---------------- 页面 ---------------- */

export function IdeaDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const { currentProjectId, projects } = useProject();
  const [confirmTrash, setConfirmTrash] = useState(false);
  const [showRevisions, setShowRevisions] = useState(false);

  const ideaQuery = useQuery({
    queryKey: ['idea', id],
    queryFn: () => api.getIdea(id!),
    enabled: !!id,
    retry: false,
  });
  const idea = ideaQuery.data;
  const pid = idea?.project_id ?? null;
  useSyncTopic(pid);

  const leaderboardQuery = useQuery({
    queryKey: ['leaderboard', pid],
    queryFn: () => api.getLeaderboard(pid!),
    enabled: !!pid,
    retry: false,
  });
  const sessionsQuery = useQuery({
    queryKey: ['idea-sessions', id],
    queryFn: () => api.listIdeaSessions(id!),
    enabled: !!id,
    retry: false,
  });
  const voyagesQuery = useQuery({
    queryKey: ['voyages', pid],
    queryFn: () => api.listVoyages(pid!),
    enabled: !!pid,
    retry: false,
  });

  const rank = useMemo(() => (id ? rankIdeas(leaderboardQuery.data ?? []).get(id) : undefined), [leaderboardQuery.data, id]);
  const titles = useMemo(() => new Map((leaderboardQuery.data ?? []).map((r) => [r.id, r.title])), [leaderboardQuery.data]);
  const matches = useMemo(
    () => (sessionsQuery.data ?? []).filter((s) => s.target_type === 'idea_match').map((s) => matchInfo(s, id ?? '')),
    [sessionsQuery.data, id],
  );
  const revisions = (sessionsQuery.data ?? []).filter((s) => s.target_type === 'idea_revision');
  const ideaTaskRunning = (voyagesQuery.data ?? []).some(
    (v) => ['idea_forge', 'idea_review', 'idea_proposal'].includes(v.kind) && ['planning', 'executing', 'verifying', 'replanning'].includes(v.status),
  );

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: ['idea', id] });
    void queryClient.invalidateQueries({ queryKey: ['ideas'] });
    void queryClient.invalidateQueries({ queryKey: ['leaderboard', pid] });
    void queryClient.invalidateQueries({ queryKey: ['forge-state'] });
    void queryClient.invalidateQueries({ queryKey: researchKeys.list });
    void queryClient.invalidateQueries({ queryKey: ['research'] });
  }

  // 选定 / 取消选定 / 淘汰 / 恢复：都是直接改状态，可以反悔
  const statusMutation = useMutation({
    mutationFn: (status: 'candidate' | 'promoted' | 'rejected') => (status === 'promoted' ? api.pickIdea(id!) : api.patchIdea(id!, { status })),
    onSuccess: (updated, requested) => {
      const wasRejected = idea?.status === 'rejected';
      toast(
        requested === 'promoted' ? tr('已选定', 'Picked') : requested === 'rejected' ? tr('已淘汰', 'Rejected') : wasRejected ? tr('已恢复', 'Restored') : tr('已取消选定', 'Unpicked'),
        'ok',
      );
      queryClient.setQueryData<IdeaDetail>(['idea', id], (prev) => (prev ? { ...prev, status: updated.status } : prev));
      invalidate();
    },
    onError: (e) => toast(errorText(e), 'error'),
  });
  const expand = useMutation({
    mutationFn: () => api.startDeepIdea(pid!, { seed: { type: 'idea', value: id! } }),
    onSuccess: (voyage) => {
      toast(tr('已开始写研究方案', 'Started writing the proposal'), 'ok');
      void queryClient.invalidateQueries({ queryKey: ['voyages'] });
      navigate(`/voyages/${voyage.id}`);
    },
    onError: (e) => toast(errorText(e), 'error'),
  });
  const trash = useMutation({
    mutationFn: () => api.trashIdea(id!),
    onSuccess: () => {
      toast(tr('已移入回收站', 'Moved to trash'), 'ok');
      invalidate();
      navigate(topicPath(pid, 'forge'));
    },
    onError: (e) => toast(errorText(e), 'error'),
    onSettled: () => setConfirmTrash(false),
  });

  // —— [[paper:uuid]] → 论文链接（标题取自依据 / 参考论文） ——
  const paperTitles = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of idea?.parent_papers ?? []) map.set(p.id, p.title);
    for (const ev of idea?.evidence ?? []) if (ev.paper_id) map.set(ev.paper_id, ev.title);
    return map;
  }, [idea]);
  const renderPaperRef = useCallback(
    (paperId: string) => (
      <Link className="wikilink" to={`/papers/${paperId}/read`} title={tr('打开这篇论文', 'Open this paper')}>
        {paperTitles.get(paperId) ?? tr('文献库里的论文', 'Paper in your library')}
      </Link>
    ),
    [paperTitles],
  );

  const body = useMemo(() => {
    if (!idea?.content) return { text: '', unsupported: [] as string[] };
    const split = splitUnsupportedSection(idea.content);
    return { text: localizeHeadings(split.body), unsupported: split.unsupported };
  }, [idea?.content]);
  const rawSections = useBodySections(body.text);
  // 研究方案的正文会把页面上已经有的东西再写一遍：开头一节是标题本身，接着一节「研究目标」
  // 和上面的「研究目标」表是同一份内容。这两节不再重复
  const sections = useMemo(
    () => (idea?.depth === 'proposal' ? tidyProposalSections(rawSections, idea.title, !!idea.goal) : rawSections),
    [rawSections, idea?.depth, idea?.title, idea?.goal],
  );

  if (ideaQuery.isLoading) {
    return (
      <div className="page fadeup idea-page">
        <LoadingState rows={5} />
      </div>
    );
  }
  if (ideaQuery.isError || !idea) {
    return (
      <div className="page fadeup idea-page">
        <ErrorState
          title={tr('无法加载这个想法，它可能已被删除', 'Couldn’t load this idea. It may have been deleted.')}
          detail={ideaQuery.error ? errorText(ideaQuery.error) : null}
          onRetry={() => void ideaQuery.refetch()}
          action={
            <Link className="btn btn-ghost sm" to={topicPath(currentProjectId, 'forge')}>
              {tr('返回想法', 'Back to ideas')}
            </Link>
          }
        />
      </div>
    );
  }

  const picked = idea.status === 'promoted';
  const rejected = idea.status === 'rejected';
  const proposal = idea.depth === 'proposal';
  const origin = originKind(idea);
  const fromList = unsupportedOf(idea);
  const unsupported = fromList.length > 0 ? fromList : body.unsupported;
  const overall = overallScore(idea.scores);
  const topicName = projects.find((p) => p.id === idea.project_id)?.name ?? '';
  const busy = statusMutation.isPending;
  const startExperiment = topicPath(idea.project_id, `experiment?new=${idea.id}`);
  const expandTitle = ideaTaskRunning ? tr('等正在运行的想法任务完成', 'Wait for the running idea task to finish') : undefined;

  const menu: DotsMenuItem[] = [
    ...(picked ? [{ key: 'unpick', label: tr('取消选定', 'Unpick'), onSelect: () => statusMutation.mutate('candidate') } as DotsMenuItem] : []),
    ...(!rejected ? [{ key: 'reject', label: tr('淘汰', 'Reject'), icon: 'x', onSelect: () => statusMutation.mutate('rejected') } as DotsMenuItem] : []),
    { key: 'trash', label: tr('移入回收站', 'Move to trash'), icon: 'trash', danger: true, separated: true, onSelect: () => setConfirmTrash(true) },
  ];

  const evidenceCount = (idea.evidence ?? []).length;
  const outline: OutlineItem[] = [
    { id: 'evidence', label: tr('文献依据', 'Evidence'), count: evidenceCount },
    ...(unsupported.length > 0 ? [{ id: 'unsupported', label: tr('尚无依据', 'Not yet supported'), count: unsupported.length }] : []),
    ...(idea.goal ? [{ id: 'goal', label: tr('研究目标', 'Research goal') }] : []),
    { id: 'plan', label: proposal ? tr('研究方案', 'Proposal') : tr('方法与实验', 'Method and experiments') },
    ...sections.filter((x) => x.title).map((x) => ({ id: `plan-${x.id}`, label: x.title, sub: true })),
    { id: 'scores', label: tr('评分', 'Scores') },
    { id: 'comparisons', label: tr('对比记录', 'Comparisons'), count: matches.length },
    { id: 'discussion', label: tr('讨论', 'Discussion') },
  ];

  return (
    <div className="page fadeup idea-page">
      <div className="idea-layout">
      <div className="idea-main">
      <Link className="task-back" to={topicPath(idea.project_id, 'forge')}>
        ← {topicName ? tr(`${topicName} · 想法`, `${topicName} · Ideas`) : tr('想法', 'Ideas')}
      </Link>
      <h1 className="task-title" title={idea.title}>
        {idea.title}
      </h1>
      {idea.summary && idea.summary.trim() !== idea.title.trim() && <p className="idea-summary">{idea.summary}</p>}

      <div className="idea-meta">
        {(picked || rejected) && (
          <span className="idea-state" data-idea-state={idea.status}>
            <span className={'task-dot ' + (picked ? 'is-ok' : '')} />
            {picked ? tr('已选定', 'Picked') : tr('已淘汰', 'Rejected')}
          </span>
        )}
        {rank && (
          <a href="#comparisons" className="is-strong" data-testid="idea-rank">
            {standingText(rank)}
          </a>
        )}
        {origin !== 'manual' && <span>{originSentence(origin)}</span>}
        {idea.source_voyage_id && (
          <Link to={`/voyages/${idea.source_voyage_id}`} data-testid="idea-source-task">
            {tr('查看生成过程', 'How it was generated')}
          </Link>
        )}
        {idea.seed_idea && (
          <span>
            {tr('由想法展开：', 'Expanded from: ')}
            <Link to={`/ideas/${idea.seed_idea.id}`}>{idea.seed_idea.title}</Link>
          </span>
        )}
        <span>{fmtTime(idea.created_at)}</span>
      </div>

      <div className="idea-actions" data-idea-actions={idea.status}>
        {rejected ? (
          <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => statusMutation.mutate('candidate')}>
            {tr('恢复', 'Restore')}
          </button>
        ) : picked ? (
          <Link className="btn btn-primary" to={startExperiment}>
            {tr('开始实验', 'Start experiment')}
          </Link>
        ) : (
          <button type="button" className="btn btn-primary" disabled={busy} onClick={() => statusMutation.mutate('promoted')}>
            {tr('选定', 'Pick')}
          </button>
        )}
        {!rejected && !proposal && (
          <button type="button" className="btn btn-ghost" disabled={expand.isPending || ideaTaskRunning} title={expandTitle} onClick={() => expand.mutate()}>
            {expand.isPending ? tr('正在开始…', 'Starting…') : tr('展开为研究方案', 'Expand into a proposal')}
          </button>
        )}
        {!rejected && !picked && (
          <Link className="btn btn-ghost" to={startExperiment}>
            {tr('开始实验', 'Start experiment')}
          </Link>
        )}
        <DotsMenu items={menu} align="left" />
        <span className="idea-actions-hint">
          {rejected
            ? tr('已淘汰的想法不参加对比，也不会出现在实验和写作的选项里。', 'Rejected ideas are left out of comparisons and aren’t offered for experiments or writing.')
            : picked
              ? tr('已选定：它会排在实验和写作的选项最前面。', 'Picked: it is offered first for experiments and writing.')
              : tr('选定你想继续做的想法；可以随时取消。', 'Pick the ideas you want to pursue; you can unpick at any time.')}
        </span>
      </div>

      <div className="idea-outline-inline">
        <IdeaOutline items={outline} />
      </div>

      <EvidenceSection idea={idea} />

      {unsupported.length > 0 && (
        <Section id="unsupported" title={tr('尚无依据', 'Not yet supported')} note={tr('这些论断在文献库里没找到依据，要靠实验来检验。', 'No paper in your library backs these claims; an experiment has to test them.')}>
          <ul className="idea-plain-list">
            {unsupported.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
        </Section>
      )}

      {idea.goal && <GoalSection goal={idea.goal} />}

      <Section id="plan" title={proposal ? tr('研究方案', 'Proposal') : tr('方法与实验', 'Method and experiments')}>
        {sections.length > 0 ? (
          <PlanSections sections={sections} renderPaperRef={renderPaperRef} anchorPrefix="plan-" collapsedPx={proposal ? 112 : undefined} />
        ) : (
          <div className="idea-empty">{tr('还没有写方法和实验。', 'No method or experiments written yet.')}</div>
        )}
        {revisions.length > 0 && (
          <>
            <button type="button" className="step-toggle" aria-expanded={showRevisions} onClick={() => setShowRevisions((v) => !v)}>
              {showRevisions ? tr('收起评审与修订', 'Hide reviews and revisions') : tr('这份方案的评审与修订', 'Reviews and revisions of this proposal')}
            </button>
            {showRevisions && (
              <div style={{ marginTop: 12 }}>
                {revisions.map((s) => (
                  <RevisionSessionBlock key={s.id} session={s} />
                ))}
              </div>
            )}
          </>
        )}
      </Section>

      <Section
        id="scores"
        title={tr('评分', 'Scores')}
        note={
          idea.scores
            ? [
                overall !== null ? tr(`综合 ${overall.toFixed(1)}，满分 10。`, `Overall ${overall.toFixed(1)} out of 10.`) : '',
                idea.origin?.novelty_scope === 'library' ? tr('新颖性只对照你的文献库判断。', 'Novelty is judged against your library only.') : '',
              ]
                .filter(Boolean)
                .join(' ')
            : undefined
        }
      >
        {idea.scores ? (
          <dl className="idea-scores">
            {SCORE_DIMS.map((d) => (
              <div key={d.key} style={{ display: 'contents' }}>
                <dt>{tr(d.zh, d.en)}</dt>
                <dd className="idea-score-n">
                  {Number.isInteger(idea.scores![d.key]) ? idea.scores![d.key] : idea.scores![d.key].toFixed(1)}
                  <span className="idea-score-of">/10</span>
                </dd>
                <dd className="idea-score-why">{humanizeFieldNames(idea.score_rationale?.[d.key] ?? '')}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <div className="idea-empty">{tr('还没有评分。', 'Not scored yet.')}</div>
        )}
      </Section>

      <Section
        id="comparisons"
        title={tr('对比记录', 'Comparisons')}
        note={matches.length > 0 ? tr('点开一场看审稿人的讨论。', 'Open one to read the reviewers’ discussion.') : undefined}
      >
        {sessionsQuery.isLoading ? (
          <LoadingState compact rows={2} />
        ) : matches.length === 0 ? (
          <div className="idea-empty">
            {tr('还没和别的想法对比过。在想法页点「对比排序」，AI 审稿人会把想法两两对比、排出名次。', 'Not compared with other ideas yet. Use Compare on the Ideas page: AI reviewers compare ideas in pairs and rank them.')}
          </div>
        ) : (
          <IdeaComparisons
            matches={matches}
            titleOf={(oid) => (oid ? (titles.get(oid) ?? tr('已删除的想法', 'Deleted idea')) : tr('未知想法', 'Unknown idea'))}
            initialOpen={searchParams.get('match')}
          />
        )}
      </Section>

      <Section id="discussion" title={tr('讨论', 'Discussion')} note={tr('下次对比时，AI 审稿人会看到这里的评论。', 'AI reviewers read these comments in the next comparison.')}>
        <DiscussionPanel ideaId={idea.id} />
      </Section>

      </div>
      <aside className="idea-aside">
        <IdeaOutline items={outline} />
      </aside>
      </div>

      <ConfirmModal
        open={confirmTrash}
        onClose={() => setConfirmTrash(false)}
        title={tr(`把「${idea.title}」移入回收站？`, `Move “${idea.title}” to the trash?`)}
        message={tr('之后可以在想法页的回收站里恢复。', 'You can restore it from the trash on the Ideas page.')}
        confirmText={tr('移入回收站', 'Move to trash')}
        danger
        busy={trash.isPending}
        onConfirm={() => trash.mutate()}
      />
    </div>
  );
}
