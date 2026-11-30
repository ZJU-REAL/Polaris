/* ============================================================
   WebSocket 通知客户端 — /ws/notifications?token=<jwt>
   断线指数退避重连；服务端推送 gate.created / gate.decided /
   voyage.status（docs/task-system.md §7（原 api-m1.md §5））+ M3 的 review.message /
   idea.status（docs/task-system.md §7（原 api-m3.md §5））+ M4 的 experiment.status
   （docs/task-system.md §7（原 api-m4.md §4））。
   ============================================================ */

import { withLangParam, type GateRead, type ReviewMessageRead } from './api';
import { wsUrl } from './endpoint';

export type NotificationMessage =
  | { type: 'gate.created'; gate: GateRead }
  | { type: 'gate.decided'; gate: GateRead }
  | { type: 'voyage.status'; voyage_id: string; status: string }
  | { type: 'voyage.ask'; voyage_id: string; question: string }
  | { type: 'review.message'; session_id: string; project_id?: string; message: ReviewMessageRead }
  | { type: 'idea.status'; idea_id: string; status: string }
  | { type: 'experiment.status'; experiment_id: string; status: string }
  | { type: 'manuscript.status'; manuscript_id: string; status: string }
  | {
      type: 'manuscript.ai_writing';
      manuscript_id: string;
      file_id: string | null;
      section: string | null;
      /** typing=正在撰写；revising=重写/精修；done=本节完成；compiling=编译中 */
      phase: 'typing' | 'revising' | 'done' | 'compiling';
    };

const MAX_BACKOFF_MS = 30_000;

/**
 * 建立通知 WS 连接。返回关闭函数（停止重连并断开）。
 * token 通过 getter 传入，重连时取最新值。
 */
export function connectNotifications(
  getTokenFn: () => string | null,
  onMessage: (msg: NotificationMessage) => void,
): () => void {
  let closed = false;
  let ws: WebSocket | null = null;
  let attempt = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;

  function scheduleReconnect() {
    if (closed) return;
    const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** attempt);
    attempt += 1;
    timer = setTimeout(open, delay);
  }

  function open() {
    if (closed) return;
    const token = getTokenFn();
    if (!token) {
      scheduleReconnect();
      return;
    }
    const url = wsUrl(withLangParam(`/ws/notifications?token=${encodeURIComponent(token)}`));
    try {
      ws = new WebSocket(url);
    } catch {
      scheduleReconnect();
      return;
    }
    ws.onopen = () => {
      attempt = 0;
    };
    ws.onmessage = (e) => {
      try {
        const msg = JSON.parse(String(e.data)) as NotificationMessage;
        if (msg && typeof msg === 'object' && 'type' in msg) onMessage(msg);
      } catch {
        /* 忽略非 JSON 消息 */
      }
    };
    ws.onclose = () => {
      ws = null;
      scheduleReconnect();
    };
    ws.onerror = () => {
      ws?.close();
    };
  }

  open();

  return () => {
    closed = true;
    if (timer !== undefined) clearTimeout(timer);
    ws?.close();
    ws = null;
  };
}
