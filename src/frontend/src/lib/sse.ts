/* ============================================================
   SSE 客户端 — fetch + ReadableStream 手写解析。
   原生 EventSource 不支持 Authorization header，故用 fetch 携带
   Bearer token；按 SSE 规范解析 event:/data:/注释行（心跳 ": ping"），
   连接断开后指数退避自动重连（成功收到响应后重置退避）。
   ============================================================ */

import { getToken, withLangParam, type TemplateDownloadProgress } from './api';
import { getLang } from './i18n';
import { apiBase } from './endpoint';

export interface SseHandlers {
  /** 每收到一个完整事件调用（event 缺省为 "message"，data 为原始字符串）。 */
  onEvent: (event: string, data: string) => void;
  /** 每次成功建立流时调用。 */
  onOpen?: () => void;
  /** 每次连接失败/中断（将自动重连）时调用。 */
  onError?: (err: unknown) => void;
}

const MAX_BACKOFF_MS = 15_000;

/** 按 SSE 规范逐行解析响应流，每个完整事件回调一次 onEvent。 */
async function readSseStream(res: Response, onEvent: (event: string, data: string) => void): Promise<void> {
  if (!res.body) throw new Error('SSE response has no body');
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let eventType = 'message';
  let dataLines: string[] = [];

  const dispatch = () => {
    if (dataLines.length > 0) {
      onEvent(eventType, dataLines.join('\n'));
    }
    eventType = 'message';
    dataLines = [];
  };

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let nl: number;
    while ((nl = buf.indexOf('\n')) >= 0) {
      let line = buf.slice(0, nl);
      buf = buf.slice(nl + 1);
      if (line.endsWith('\r')) line = line.slice(0, -1);
      if (line === '') {
        dispatch();
        continue;
      }
      if (line.startsWith(':')) continue; // 注释行 = 心跳，忽略
      const colon = line.indexOf(':');
      const field = colon === -1 ? line : line.slice(0, colon);
      let value2 = colon === -1 ? '' : line.slice(colon + 1);
      if (value2.startsWith(' ')) value2 = value2.slice(1);
      if (field === 'event') {
        eventType = value2;
      } else if (field === 'data') {
        dataLines.push(value2);
      }
      // id / retry 字段 M1 不用，忽略
    }
  }
  dispatch();
}

/**
 * 订阅 `/api{path}` 的 SSE 流。返回取消函数（中止连接并停止重连）。
 */
export function subscribeSse(path: string, handlers: SseHandlers): () => void {
  let stopped = false;
  let ctrl = new AbortController();
  let attempt = 0;

  async function loop(): Promise<void> {
    while (!stopped) {
      ctrl = new AbortController();
      try {
        // 界面语言：头里给一份，地址上也带一份（重连时按当时的语言）
        const headers: Record<string, string> = { Accept: 'text/event-stream', 'Accept-Language': getLang() };
        const token = getToken();
        if (token) headers.Authorization = `Bearer ${token}`;
        const res = await fetch(`${apiBase()}${withLangParam(path)}`, { headers, signal: ctrl.signal });
        if (!res.ok) throw new Error(`SSE HTTP ${res.status}`);
        attempt = 0;
        handlers.onOpen?.();
        await readSseStream(res, handlers.onEvent);
        // 服务端正常关闭（如 voyage 到终态）——仍走重连逻辑，由调用方在
        // 状态变为终态后取消订阅。
      } catch (err) {
        if (stopped || ctrl.signal.aborted) return;
        handlers.onError?.(err);
      }
      if (stopped) return;
      const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** attempt);
      attempt += 1;
      await new Promise((r) => setTimeout(r, delay));
    }
  }

  void loop();

  return () => {
    stopped = true;
    ctrl.abort();
  };
}

/* ============================================================
   一次性 POST + SSE 响应流（AI 伴读 chat 用）。
   与 subscribeSse 的区别：带 JSON body、不自动重连——一问一答，
   流结束（done / error 事件或服务端关流）即完成。
   ============================================================ */

export interface PostSseHandlers {
  /** 每收到一个完整事件（delta / done / error …）调用。 */
  onEvent: (event: string, data: string) => void;
  /** 流正常读完（服务端关流）。 */
  onClose?: () => void;
  /** 连接/HTTP 层错误（主动 abort 不触发）。 */
  onError?: (err: unknown) => void;
}

/**
 * POST `/api{path}`（JSON body）并按 SSE 解析响应流。
 * 返回中止函数（断开连接，不再回调）。
 */
export function postSse(path: string, body: unknown, handlers: PostSseHandlers): () => void {
  const ctrl = new AbortController();

  void (async () => {
    try {
      const headers: Record<string, string> = {
        Accept: 'text/event-stream',
        'Content-Type': 'application/json',
        'Accept-Language': getLang(),
      };
      const token = getToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      const res = await fetch(`${apiBase()}${path}`, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal: ctrl.signal,
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const j: unknown = await res.json();
          if (j && typeof j === 'object' && 'detail' in j) {
            const d = (j as { detail: unknown }).detail;
            detail = typeof d === 'string' ? d : JSON.stringify(d);
          }
        } catch {
          /* keep status */
        }
        throw new Error(detail);
      }
      await readSseStream(res, handlers.onEvent);
      if (!ctrl.signal.aborted) handlers.onClose?.();
    } catch (err) {
      if (!ctrl.signal.aborted) handlers.onError?.(err);
    }
  })();

  return () => ctrl.abort();
}

/** AI 伴读：POST /papers/{id}/chat 流式问答（delta 增量 → done/error 结束）。 */
export function chatPaperSse(
  paperId: string,
  input: {
    question: string;
    history: { role: 'user' | 'assistant'; content: string }[];
    /** 用户在 / 选择器里挑中的其他文献 id：伴读会检索它们作为对比/参考上下文 */
    context_paper_ids?: string[];
  },
  handlers: PostSseHandlers,
): () => void {
  return postSse(`/papers/${paperId}/chat`, input, handlers);
}

/** 文献库对话：POST /projects/{pid}/chat（sources 引用清单 → delta* → done/error）。 */
export function chatLibrarySse(
  projectId: string,
  input: { question: string; history: { role: 'user' | 'assistant'; content: string }[] },
  handlers: PostSseHandlers,
): () => void {
  return postSse(`/projects/${projectId}/chat`, input, handlers);
}

/** 课题相关研究对话：POST /projects/{pid}/shelf/chat（sources → delta* → done/error）。 */
export function chatShelfSse(
  projectId: string,
  input: { question: string; history: { role: 'user' | 'assistant'; content: string }[] },
  handlers: PostSseHandlers,
): () => void {
  return postSse(`/projects/${projectId}/shelf/chat`, input, handlers);
}

/** 个人文献库对话：POST /library/chat（sources → delta* → done/error）。 */
export function chatPersonalSse(
  input: { question: string; history: { role: 'user' | 'assistant'; content: string }[] },
  handlers: PostSseHandlers,
): () => void {
  return postSse('/library/chat', input, handlers);
}

/** 每日新论文池对话：POST /daily/chat（sources → delta* → done/error，语料为最近 7 天的池）。 */
export function chatDailySse(
  input: { question: string; history: { role: 'user' | 'assistant'; content: string }[] },
  handlers: PostSseHandlers,
): () => void {
  return postSse('/daily/chat', input, handlers);
}

/** 独立库对话：POST /libraries/{id}/chat（事件协议同 chatLibrarySse）。 */
export function chatLibraryByIdSse(
  libraryId: string,
  input: { question: string; history: { role: 'user' | 'assistant'; content: string }[] },
  handlers: PostSseHandlers,
): () => void {
  return postSse(`/libraries/${libraryId}/chat`, input, handlers);
}

/** 写作辅助：POST /manuscripts/{id}/assist（delta* → warnings? → done/error）。 */
export interface AssistInput {
  mode: 'polish' | 'rewrite' | 'continue';
  text?: string;
  instruction?: string;
  before?: string;
  after?: string;
}

export function assistManuscriptSse(
  manuscriptId: string,
  input: AssistInput,
  handlers: PostSseHandlers,
): () => void {
  return postSse(`/manuscripts/${manuscriptId}/assist`, input, handlers);
}

/**
 * 订阅官方模板按需下载进度：
 * event=progress → onProgress(整个 progress 对象)；
 * event=done → onDone(template_id)；event=error → onError(detail)。
 * 到 done/error 后自动停止订阅。返回取消函数。
 */
export function subscribeTemplateDownloadProgress(
  key: string,
  handlers: {
    onProgress: (p: TemplateDownloadProgress) => void;
    onDone: (templateId: string) => void;
    onError: (detail: string) => void;
  },
): () => void {
  let cancel: () => void = () => {};
  let stopped = false;
  const stop = () => {
    stopped = true;
    cancel();
  };
  cancel = subscribeSse(`/manuscripts/templates/download/${encodeURIComponent(key)}/progress`, {
    onEvent: (event, data) => {
      if (stopped) return;
      if (event === 'progress') {
        try {
          handlers.onProgress(JSON.parse(data) as TemplateDownloadProgress);
        } catch {
          /* 忽略解析失败的片段 */
        }
      } else if (event === 'done') {
        let templateId = '';
        try {
          templateId = (JSON.parse(data) as { template_id: string }).template_id;
        } catch {
          /* keep empty */
        }
        handlers.onDone(templateId);
        stop();
      } else if (event === 'error') {
        let detail = 'download failed';
        try {
          detail = (JSON.parse(data) as { detail: string }).detail || detail;
        } catch {
          /* keep default */
        }
        handlers.onError(detail);
        stop();
      }
    },
  });
  return stop;
}
