import { useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { Icon } from '../../components/ui/Icon';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { api, type DailyPaperItem } from '../../lib/api';
import { fmtRelative, fmtTime } from '../../lib/format';
import { tr } from '../../lib/i18n';
import { PaperKicker } from '../shared/PaperDetail';
import { PaperRow, shortAuthors } from '../shared/PaperRow';

/* ============================================================
   我的文献库 · 来自每日新论文：每日新论文里点过赞的论文。
   池子只保留 7 天，过期条目会随之从这里消失。
   和收藏同一套样子：左边论文行，右边详情（出处 · 标题 · 作者 · 摘要）。
   ============================================================ */

const PAGE_SIZE = 20;

/** 轻量详情：daily 条目与库条目结构不同，单独渲染，但用同一套详情头。 */
function LikedDetail({ p, onBack }: { p: DailyPaperItem; onBack: () => void }) {
  const authors = p.authors.map((a) => a.name).filter(Boolean).join(', ');
  return (
    <div className="scroll fadeup pd-pane" key={p.entry_id} data-testid="liked-detail">
      <button type="button" className="btn btn-plain sm lib-back" onClick={onBack}>
        <Icon name="chevron" size={12} style={{ transform: 'rotate(180deg)' }} />
        {tr('返回列表', 'Back to the list')}
      </button>
      <PaperKicker
        year={p.year}
        venue={p.primary_category}
        arxivId={p.arxiv_id}
        url={p.url}
        extra={p.liked_at ? tr(`${fmtRelative(p.liked_at)}赞过`, `liked ${fmtRelative(p.liked_at)}`) : undefined}
      />
      <h1 className="pd-title">{p.title}</h1>
      {authors && <div className="pd-affil" style={{ fontSize: 'var(--fs-body)', color: 'var(--text-2)' }}>{authors}</div>}
      {p.published_at && (
        <div className="pd-affil">
          {tr('发布于 ', 'Published ')}
          {fmtTime(p.published_at)}
        </div>
      )}
      {p.abstract ? (
        <>
          <div className="pd-tabs" role="presentation">
            <span className="pd-tab is-active">{tr('摘要', 'Abstract')}</span>
          </div>
          <div className="pd-abstract">{p.abstract}</div>
        </>
      ) : (
        <p className="pd-empty" style={{ color: 'var(--text-3)' }}>{tr('这篇没有摘要。', 'This one has no abstract.')}</p>
      )}
    </div>
  );
}

export function DailyLikedTab() {
  const [page, setPage] = useState(1);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: ['daily-liked', page],
    queryFn: () => api.listMyDailyLiked({ page, size: PAGE_SIZE }),
    retry: false,
    placeholderData: keepPreviousData,
  });
  const items = listQuery.data?.items ?? [];
  const total = listQuery.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const selected = items.find((p) => p.entry_id === selectedId) ?? null;

  // 一篇都没有：整块一句说明，不留空的详情栏
  if (!listQuery.isLoading && !listQuery.isError && items.length === 0) {
    return (
      <div style={{ margin: 'auto', padding: 24 }}>
        <EmptyState
          icon="heart"
          title={tr('还没有赞过的论文', 'No liked papers yet')}
          desc={tr(
            '在每日新论文里点赞的论文会在这里留 7 天。',
            'Papers you like in Daily papers stay here for 7 days.',
          )}
        />
      </div>
    );
  }

  return (
    <div className={'split lib-split' + (selected ? ' has-selection' : '')}>
      {/* —— 左：列表 —— */}
      <div className="split-list">
        <div className="scroll" style={{ overflowY: 'auto', flex: 1 }}>
          {listQuery.isLoading ? (
            <LoadingState rows={5} />
          ) : listQuery.isError ? (
            <EmptyState
              compact
              icon="x"
              title={tr('无法加载赞过的论文', 'Couldn’t load liked papers')}
              desc={tr('请确认本机引擎正在运行，然后重试。', 'Make sure the local engine is running, then try again.')}
              action={
                <button className="btn btn-soft sm" onClick={() => void listQuery.refetch()}>
                  {tr('重试', 'Retry')}
                </button>
              }
            />
          ) : (
            items.map((p) => (
              <PaperRow
                key={p.entry_id}
                title={p.title}
                meta={[
                  shortAuthors(p.authors),
                  p.year,
                  p.primary_category,
                  p.liked_at ? tr(`${fmtRelative(p.liked_at)}赞过`, `liked ${fmtRelative(p.liked_at)}`) : null,
                ]}
                summary={p.abstract}
                active={p.entry_id === selectedId}
                onClick={() => setSelectedId(p.entry_id)}
                testId="liked-row"
              />
            ))
          )}
        </div>

        <div className="pl-foot">
          <span>{tr(`共 ${total} 篇，保留 7 天`, `${total} ${total === 1 ? 'paper' : 'papers'}, kept 7 days`)}</span>
          {pages > 1 && (
            <span className="row gap6" style={{ marginLeft: 'auto' }}>
              <button className="btn btn-plain xs" disabled={page <= 1} onClick={() => setPage((n) => n - 1)}>
                {tr('上一页', 'Prev')}
              </button>
              <span>{tr(`${page} / ${pages}`, `${page} / ${pages}`)}</span>
              <button className="btn btn-plain xs" disabled={page >= pages} onClick={() => setPage((n) => n + 1)}>
                {tr('下一页', 'Next')}
              </button>
            </span>
          )}
        </div>
      </div>

      {/* —— 右：详情 —— */}
      <div className="split-detail">
        {selected ? (
          <LikedDetail p={selected} onBack={() => setSelectedId(null)} />
        ) : (
          <div className="empty" style={{ margin: 'auto' }}>
            {tr('从列表中选择一篇论文', 'Select a paper from the list')}
          </div>
        )}
      </div>
    </div>
  );
}
