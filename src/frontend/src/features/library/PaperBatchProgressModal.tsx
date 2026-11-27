import { useEffect, useMemo, useRef, useState } from 'react';
import { Modal } from '../../components/ui/Modal';
import type { PaperBatchItemResult } from '../../lib/api';
import { clickable } from '../../lib/a11y';
import { tr } from '../../lib/i18n';
import { subscribeSse } from '../../lib/sse';
import { StatusDot, type DotTone } from '../voyages/shared/StatusDot';
import './batchProgress.css';

/* ============================================================
   批量添加论文的进度（编号 / BibTeX / Zotero 共用）。和任务页的进度同一种写法：
   一条细进度条、一句平实的数字，下面每篇一行：标题 + 一个点一个词。
   ============================================================ */

export interface BatchSummary {
  created: number;
  existing: number;
  invalid: number;
  failed: number;
}

const EMPTY_SUMMARY: BatchSummary = { created: 0, existing: 0, invalid: 0, failed: 0 };

/** 每篇的状态：一个点 + 一个词（和任务页的步骤同一种写法）。 */
function itemState(item: PaperBatchItemResult): { tone: DotTone; zh: string; en: string } {
  if (item.status === 'created' && item.processing) return { tone: 'active', zh: '补全信息中', en: 'Fetching details' };
  if (item.status === 'created') return { tone: 'ok', zh: '已加入', en: 'Added' };
  if (item.status === 'existing') return { tone: 'idle', zh: '已在库里', en: 'Already there' };
  if (item.status === 'invalid') return { tone: 'warn', zh: '认不出这个编号', en: 'Not recognised' };
  return { tone: 'err', zh: '没能加入', en: 'Couldn’t add' };
}

/** 一句话的数字：新加入几篇、已在库里几篇、几篇没能加入（是 0 的不说）。 */
export function batchCountLine(summary: BatchSummary, completed: number, total: number, processing: number): string {
  const failed = summary.invalid + summary.failed;
  const zh: string[] = [];
  const en: string[] = [];
  if (summary.created) {
    zh.push(`新加入 ${summary.created} 篇`);
    en.push(`${summary.created} added`);
  }
  if (summary.existing) {
    zh.push(`${summary.existing} 篇已在库里`);
    en.push(`${summary.existing} already there`);
  }
  if (failed) {
    zh.push(`${failed} 篇没能加入`);
    en.push(`${failed} couldn’t be added`);
  }
  if (processing) {
    zh.push(`${processing} 篇还在补全信息`);
    en.push(`${processing} still fetching details`);
  }
  const head = completed < total ? tr(`已处理 ${completed}/${total}`, `${completed} of ${total} done`) : '';
  const body = tr(zh.join('，'), en.join(', '));
  if (head && body) return tr(`${head}：${body}`, `${head}: ${body}`);
  return head || body;
}

/** 标题跟着状态走（进行中 / 完成 / 失败），不让完成后的对勾旁边还是进行中的说法。 */
export function batchProgressTitle(state: 'running' | 'done' | 'failed', total?: number): string {
  if (state === 'failed') return tr('没能添加这些论文', 'Couldn’t add the papers');
  if (state === 'done') return tr('添加完成', 'Done adding papers');
  if (total) return tr(`正在添加 ${total} 篇论文`, `Adding ${total} ${total === 1 ? 'paper' : 'papers'}`);
  return tr('正在添加论文', 'Adding papers');
}

export interface PaperBatchProgressModalProps {
  taskId: string;
  total: number;
  onClose: () => void;
  onDone?: () => void;
  onOpenPaper?: (paperId: string) => void;
}

export function PaperBatchProgressModal({
  taskId,
  total,
  onClose,
  onDone,
  onOpenPaper,
}: PaperBatchProgressModalProps) {
  const [items, setItems] = useState<Record<number, PaperBatchItemResult>>({});
  const [completed, setCompleted] = useState(0);
  const [summary, setSummary] = useState<BatchSummary>(EMPTY_SUMMARY);
  const [done, setDone] = useState(false);
  const [fatal, setFatal] = useState<string | null>(null);
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;

  useEffect(() => {
    let stopped = false;
    const cancel = subscribeSse(`/paper-tasks/${taskId}/events`, {
      onEvent: (event, data) => {
        if (stopped) return;
        try {
          if (event === 'batch_item') {
            const item = JSON.parse(data) as PaperBatchItemResult;
            setItems((prev) => ({ ...prev, [item.index]: item }));
          } else if (event === 'batch_enriched') {
            const payload = JSON.parse(data) as { index: number };
            setItems((prev) => {
              const item = prev[payload.index];
              return item ? { ...prev, [payload.index]: { ...item, processing: false } } : prev;
            });
          } else if (event === 'batch_progress') {
            const progress = JSON.parse(data) as BatchSummary & { completed: number };
            setCompleted(progress.completed);
            setSummary({
              created: progress.created,
              existing: progress.existing,
              invalid: progress.invalid,
              failed: progress.failed,
            });
          } else if (event === 'done') {
            const result = JSON.parse(data) as BatchSummary;
            setSummary(result);
            setCompleted(total);
            setDone(true);
            stopped = true;
            cancel();
            onDoneRef.current?.();
          } else if (event === 'error') {
            const result = JSON.parse(data) as { message?: string };
            setFatal(result.message || tr('批量添加失败', 'Batch import failed'));
            stopped = true;
            cancel();
          }
        } catch {
          /* 忽略无法解析的事件片段，后续回放仍可继续。 */
        }
      },
    });
    return () => {
      stopped = true;
      cancel();
    };
  }, [taskId, total]);

  const orderedItems = useMemo(
    () => Object.values(items).sort((left, right) => left.index - right.index),
    [items],
  );
  const percent = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
  const stillProcessing = orderedItems.filter((item) => item.processing).length;

  const state: 'running' | 'done' | 'failed' = fatal ? 'failed' : done ? 'done' : 'running';

  return (
    <Modal
      open
      onClose={onClose}
      width={560}
      title={batchProgressTitle(state, total)}
      footer={
        <button className="btn btn-ghost sm" onClick={onClose}>
          {done || fatal ? tr('完成', 'Done') : tr('在后台继续', 'Keep going in the background')}
        </button>
      }
    >
      {!done && !fatal && (
        <div className="bp-bar" aria-hidden>
          <i style={{ width: `${percent}%` }} />
        </div>
      )}
      <p className="bp-count" data-testid="batch-count">
        {batchCountLine(summary, completed, total, stillProcessing) || tr('正在读取…', 'Reading…')}
      </p>
      {fatal && <p className="bp-fatal">{fatal}</p>}

      <ul className="bp-list" data-testid="batch-items">
        {orderedItems.map((item) => {
          const st = itemState(item);
          const name = item.title || item.input;
          return (
            <li key={item.index} className="bp-item">
              <div className="bp-main">
                {item.paper_id && item.title && onOpenPaper ? (
                  <span className="bp-title is-link" title={item.title} {...clickable(() => onOpenPaper(item.paper_id as string))}>
                    {name}
                  </span>
                ) : (
                  <span className="bp-title" title={name}>
                    {name}
                  </span>
                )}
                {item.error ? (
                  <span className="bp-sub is-error">{item.title ? `${item.input} · ` : ''}{item.error}</span>
                ) : item.title ? (
                  <span className="bp-sub">{item.input}</span>
                ) : null}
              </div>
              <span className="bp-state">
                <StatusDot tone={st.tone} label={tr(st.zh, st.en)} />
              </span>
            </li>
          );
        })}
      </ul>
    </Modal>
  );
}
