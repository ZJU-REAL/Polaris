import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, type ExtractionBackfillProgress } from '../../lib/api';
import { tr } from '../../lib/i18n';
import { subscribeSse } from '../../lib/sse';
import { toast } from '../../components/ui/Toast';

/* ============================================================
   方法 / 研究缺口页空状态里唯一的按钮：「从全文提取方法与问题」。
   研究任务建起来的库有全文、却没抽过方法卡和缺口（每篇一次模型调用，
   引擎只在用户要的时候才抽）。点了在后台跑，这里一条细进度条 + 一句数字；
   跑完刷新两页。离开再回来，正在跑的任务会接着显示。
   ============================================================ */

export function ExtractFromFullText({ libraryId }: { libraryId: string }) {
  const queryClient = useQueryClient();
  const stateKey = ['library-extraction-backfill', libraryId];
  const { data: state } = useQuery({
    queryKey: stateKey,
    queryFn: () => api.getExtractionBackfill(libraryId),
    retry: false,
  });
  const [taskId, setTaskId] = useState<string | null>(null);
  const [progress, setProgress] = useState<ExtractionBackfillProgress | null>(null);
  const [starting, setStarting] = useState(false);
  const [finished, setFinished] = useState<ExtractionBackfillProgress | null>(null);

  // 进页面时已经有一个在跑：接着显示它的进度
  const runningId = taskId ?? (state?.running ? state.task_id : null);

  useEffect(() => {
    if (!runningId) return;
    const cancel = subscribeSse(`/paper-tasks/${runningId}/events`, {
      onEvent(event, data) {
        let payload: Partial<ExtractionBackfillProgress> & { message?: string } = {};
        try {
          payload = JSON.parse(data);
        } catch {
          return;
        }
        if (event === 'extraction_progress') {
          setProgress(payload as ExtractionBackfillProgress);
        } else if (event === 'done' || event === 'error') {
          cancel();
          setTaskId(null);
          setProgress(null);
          if (event === 'done') setFinished(payload as ExtractionBackfillProgress);
          else toast(tr('提取没能完成，请稍后再试', 'Extraction didn’t finish. Try again later.'), 'error');
          void queryClient.invalidateQueries({ queryKey: ['library-methods', libraryId] });
          void queryClient.invalidateQueries({ queryKey: ['library-gaps', libraryId] });
          void queryClient.invalidateQueries({ queryKey: ['library-extraction-backfill', libraryId] });
        }
      },
    });
    return cancel;
  }, [runningId, libraryId, queryClient]);

  async function start() {
    setStarting(true);
    setFinished(null);
    try {
      const res = await api.startExtractionBackfill(libraryId);
      if (res.task_id) setTaskId(res.task_id);
      else void queryClient.invalidateQueries({ queryKey: stateKey });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      toast(`${tr('无法开始提取', 'Couldn’t start extracting')}：${message}`, 'error');
    } finally {
      setStarting(false);
    }
  }

  if (runningId) {
    const total = progress?.total ?? state?.pending ?? 0;
    const done = progress?.done ?? 0;
    const percent = total > 0 ? Math.round((done / total) * 100) : 0;
    return (
      <div className="kn-extract" role="status" aria-live="polite">
        <div className="kn-extract-bar" aria-hidden>
          <i style={{ width: `${percent}%` }} />
        </div>
        <span className="kn-extract-line">
          {total > 0
            ? tr(`正在从全文提取，已完成 ${done}/${total} 篇`, `Extracting from full text: ${done} of ${total} papers`)
            : tr('正在从全文提取…', 'Extracting from full text…')}
        </span>
      </div>
    );
  }

  // 跑完了但两页仍空（模型没抽出内容 / 都失败了）：说一句，不再给按钮之外的东西
  const nothingCame = finished && finished.extracted === 0;
  if (!state || state.pending === 0) {
    return nothingCame ? (
      <span className="kn-extract-line">{tr('没有提取出内容，可以稍后再试。', 'Nothing was extracted. Try again later.')}</span>
    ) : null;
  }
  return (
    <div className="kn-extract">
      <button className="btn btn-soft sm" disabled={starting} onClick={() => void start()}>
        {tr('从全文提取方法与问题', 'Extract methods and questions')}
      </button>
      <span className="kn-extract-line">
        {nothingCame
          ? tr('上次没有提取出内容，可以再试一次。', 'Nothing was extracted last time. You can try again.')
          : tr(`${state.pending} 篇论文有全文，提取要调用模型`, `${state.pending} papers have full text. Extracting uses the model.`)}
      </span>
    </div>
  );
}
