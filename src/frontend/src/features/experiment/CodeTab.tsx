import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { EditorState } from '@codemirror/state';
import { EditorView } from '@codemirror/view';
import { basicSetup } from 'codemirror';
import { StreamLanguage } from '@codemirror/language';
import { python } from '@codemirror/legacy-modes/mode/python';
import { shell } from '@codemirror/legacy-modes/mode/shell';
import { json } from '@codemirror/legacy-modes/mode/javascript';
import { yaml } from '@codemirror/legacy-modes/mode/yaml';
import { api, type ExperimentCodeEntry, type ExperimentDetail } from '../../lib/api';
import { Icon } from '../../components/ui/Icon';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { toast } from '../../components/ui/Toast';
import { tr } from '../../lib/i18n';

/* ============================================================
   代码页签：和实验页其他页签同宽（不再把页面撑到 1180px）。
     一行来源（实时 / 保存的副本 · 目录）+ 下载全部 / 刷新
     左边安静的文件列表（目录可折叠），右边只读查看器（行号 / 高亮 / 搜索）；
     长行在查看器里横向滚动，不折行、也不撑开页面。
     主区窄（≤ 900px）时文件列表换成一个下拉，查看器占满宽度。
   SSH 实时读 workdir，实验活动期间自动刷新。
   ============================================================ */

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/** 触发浏览器保存（blob → 临时 objectURL → <a download>）。 */
function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

/** 按扩展名挑语法高亮（legacy-modes 流式语法，包体已有依赖）。 */
function langExtensions(path: string) {
  if (path.endsWith('.py')) return [StreamLanguage.define(python)];
  if (path.endsWith('.sh') || path.endsWith('.bash')) return [StreamLanguage.define(shell)];
  if (path.endsWith('.json')) return [StreamLanguage.define(json)];
  if (path.endsWith('.yaml') || path.endsWith('.yml')) return [StreamLanguage.define(yaml)];
  if (path.endsWith('.txt') || path.endsWith('.log') || path.endsWith('.md')) return [];
  return [];
}

/* 查看器主题：颜色取 tokens；等宽、行号沟槽弱化（VS Code 观感） */
const viewerTheme = EditorView.theme({
  '&': {
    height: '100%',
    fontSize: '13px',
    backgroundColor: 'var(--surface)',
    color: 'var(--text)',
  },
  '.cm-content': { fontFamily: 'var(--mono)', padding: '10px 0' },
  '.cm-scroller': { overflow: 'auto' },
  '.cm-gutters': {
    backgroundColor: 'var(--surface-2)',
    color: 'var(--text-3)',
    border: 'none',
    fontFamily: 'var(--mono)',
    fontSize: '11px',
  },
  '.cm-activeLine': { backgroundColor: 'transparent' },
  '.cm-activeLineGutter': { backgroundColor: 'transparent' },
  '&.cm-focused': { outline: 'none' },
});

/** 只读 CodeMirror 查看器（每次内容/文件切换重建实例）。 */
function CodeViewer({ content, path }: { content: string; path: string }) {
  const hostRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const view = new EditorView({
      state: EditorState.create({
        doc: content,
        extensions: [
          basicSetup,
          ...langExtensions(path),
          viewerTheme,
          EditorState.readOnly.of(true),
          EditorView.editable.of(false),
        ],
      }),
      parent: host,
    });
    return () => view.destroy();
  }, [content, path]);
  return <div ref={hostRef} className="code-viewer" />;
}

/* ---------------- 文件树 ---------------- */

interface TreeDir {
  name: string;
  path: string;
  dirs: Map<string, TreeDir>;
  files: ExperimentCodeEntry[];
}

function buildTree(files: ExperimentCodeEntry[]): TreeDir {
  const root: TreeDir = { name: '', path: '', dirs: new Map(), files: [] };
  for (const f of files) {
    const parts = f.path.split('/');
    let node = root;
    for (let i = 0; i < parts.length - 1; i++) {
      const seg = parts[i]!;
      const dirPath = parts.slice(0, i + 1).join('/');
      if (!node.dirs.has(seg)) node.dirs.set(seg, { name: seg, path: dirPath, dirs: new Map(), files: [] });
      node = node.dirs.get(seg)!;
    }
    node.files.push(f);
  }
  return root;
}

function TreeLevel({
  dir,
  depth,
  selected,
  collapsed,
  onToggle,
  onSelect,
}: {
  dir: TreeDir;
  depth: number;
  selected: string | null;
  collapsed: Set<string>;
  onToggle: (p: string) => void;
  onSelect: (p: string) => void;
}) {
  const dirs = [...dir.dirs.values()].sort((a, b) => a.name.localeCompare(b.name));
  const files = [...dir.files].sort((a, b) => a.path.localeCompare(b.path));
  return (
    <>
      {dirs.map((d) => {
        const closed = collapsed.has(d.path);
        return (
          <div key={d.path}>
            <button
              type="button"
              className="code-row is-dir"
              aria-expanded={!closed}
              style={{ paddingLeft: 8 + depth * 14 }}
              onClick={() => onToggle(d.path)}
            >
              <Icon name="chevron" size={10} style={{ transform: closed ? 'none' : 'rotate(90deg)', flexShrink: 0 }} />
              <span className="code-name">{d.name}</span>
            </button>
            {!closed && (
              <TreeLevel dir={d} depth={depth + 1} selected={selected} collapsed={collapsed} onToggle={onToggle} onSelect={onSelect} />
            )}
          </div>
        );
      })}
      {files.map((f) => {
        const name = f.path.split('/').pop()!;
        const isSel = selected === f.path;
        return (
          <button
            key={f.path}
            type="button"
            className={'code-row' + (isSel ? ' is-on' : '')}
            aria-current={isSel ? 'true' : undefined}
            style={{ paddingLeft: 22 + depth * 14 }}
            onClick={() => onSelect(f.path)}
            title={f.path}
          >
            <span className="code-name">{name}</span>
            <span className="code-size">{fmtBytes(f.size)}</span>
          </button>
        );
      })}
    </>
  );
}

/* ---------------- Tab 主体 ---------------- */

export function CodeTab({ exp, active }: { exp: ExperimentDetail; active: boolean }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [zipping, setZipping] = useState(false);
  // 文件树宽度：可拖拽调整并记住（localStorage）
  const [treeW, setTreeW] = useState<number>(() => {
    const saved = Number(localStorage.getItem('polaris.codeTreeW'));
    return Number.isFinite(saved) && saved >= 160 && saved <= 520 ? saved : 240;
  });
  const dragState = useRef<{ startX: number; startW: number } | null>(null);
  const onDividerDown = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    dragState.current = { startX: e.clientX, startW: treeW };
    const onMove = (ev: MouseEvent) => {
      const st = dragState.current;
      if (!st) return;
      const w = Math.min(520, Math.max(160, st.startW + (ev.clientX - st.startX)));
      setTreeW(w);
    };
    const onUp = () => {
      dragState.current = null;
      setTreeW((w) => {
        localStorage.setItem('polaris.codeTreeW', String(w));
        return w;
      });
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  }, [treeW]);

  const downloadZip = useCallback(async () => {
    setZipping(true);
    try {
      const blob = await api.fetchExperimentCodeArchive(exp.id);
      saveBlob(blob, `experiment-${exp.id.slice(0, 8)}-code.zip`);
    } catch {
      toast(tr('打包下载失败，请重试', 'Couldn’t download the zip. Try again.'), 'error');
    } finally {
      setZipping(false);
    }
  }, [exp.id]);

  const downloadFile = useCallback(async (path: string) => {
    try {
      const blob = await api.fetchExperimentCodeFileRaw(exp.id, path);
      saveBlob(blob, path.split('/').pop() ?? path);
    } catch {
      toast(tr('文件下载失败，请重试', 'Couldn’t download the file. Try again.'), 'error');
    }
  }, [exp.id]);
  const listing = useQuery({
    queryKey: ['experiment', exp.id, 'code'],
    queryFn: () => api.getExperimentCode(exp.id),
    refetchInterval: active ? 15_000 : false,
  });
  const file = useQuery({
    queryKey: ['experiment', exp.id, 'code-file', selected],
    queryFn: () => api.getExperimentCodeFile(exp.id, selected!),
    enabled: selected != null,
    refetchInterval: active && selected != null ? 15_000 : false,
  });
  const files = listing.data?.files ?? [];
  const tree = useMemo(() => buildTree(files), [files]);

  // 首次加载后默认选中入口文件
  useEffect(() => {
    if (selected != null || files.length === 0) return;
    const prefer = ['run.sh', 'train.py', 'requirements.txt'];
    setSelected(prefer.find((p) => files.some((f) => f.path === p)) ?? files[0]!.path);
  }, [files, selected]);

  if (listing.isLoading) return <LoadingState rows={4} />;
  if (files.length === 0) {
    return (
      <EmptyState
        icon="git"
        title={tr('还没有代码', 'No code yet')}
        desc={tr('环境搭好后，实验代码会出现在这里。', 'The experiment’s code appears here once setup is done.')}
      />
    );
  }
  const live = listing.data?.source === 'ssh';
  const sorted = [...files].sort((x, y) => x.path.localeCompare(y.path));
  return (
    <div className="fadeup code-tab" data-testid="exp-code">
      {/* 一行：代码从哪来 + 下载全部 / 刷新 */}
      <div className="code-head">
        <span className="code-source" title={listing.data?.workdir ?? undefined}>
          {live ? tr('服务器上的实时代码', 'Live from the server') : tr('保存的副本', 'Saved copy')}
          {listing.data?.workdir && <span className="code-workdir"> · {listing.data.workdir}</span>}
        </span>
        <button className="btn btn-plain xs" disabled={zipping} onClick={() => void downloadZip()}>
          <Icon name="download" size={12} />
          {zipping ? tr('打包中…', 'Zipping…') : tr('下载全部', 'Download all')}
        </button>
        <button
          className="btn btn-plain xs"
          title={tr('重新读取', 'Reload')}
          onClick={() => { void listing.refetch(); void file.refetch(); }}
        >
          <Icon name="refresh" size={12} />
          {tr('刷新', 'Refresh')}
        </button>
      </div>

      {/* 窄屏：文件换成一个下拉 */}
      <select
        className="input code-pick"
        value={selected ?? ''}
        onChange={(e) => setSelected(e.target.value)}
        aria-label={tr('选择文件', 'Choose a file')}
      >
        {sorted.map((f) => (
          <option key={f.path} value={f.path}>
            {f.path} · {fmtBytes(f.size)}
          </option>
        ))}
      </select>

      <div className="code-shell" style={{ ['--code-tree-w' as string]: `${treeW}px` }}>
        <nav className="code-tree" aria-label={tr('文件', 'Files')}>
          <TreeLevel
            dir={tree}
            depth={0}
            selected={selected}
            collapsed={collapsed}
            onToggle={(p) =>
              setCollapsed((prev) => {
                const next = new Set(prev);
                if (next.has(p)) next.delete(p);
                else next.add(p);
                return next;
              })
            }
            onSelect={setSelected}
          />
        </nav>
        {/* 拖动调整文件列表宽度 */}
        <div className="code-divider" onMouseDown={onDividerDown} title={tr('拖动调整宽度', 'Drag to resize')} />
        <div className="code-pane">
          <div className="code-file-bar">
            <span className="code-file-path" title={selected ?? undefined}>{selected ?? ''}</span>
            {file.data?.truncated && !file.data.binary && (
              <span className="code-note">{tr('只显示前 200 KB', 'First 200 KB only')}</span>
            )}
            {selected && (
              <button
                className="btn btn-plain xs"
                title={tr('下载这个文件', 'Download this file')}
                onClick={() => void downloadFile(selected)}
              >
                <Icon name="download" size={12} />
                {tr('下载', 'Download')}
              </button>
            )}
          </div>
          <div className="code-body">
            {file.isLoading ? (
              <LoadingState rows={6} />
            ) : file.isError ? (
              <p className="code-msg">{tr('没能读到这个文件。', 'Couldn’t read this file.')}</p>
            ) : file.data ? (
              file.data.binary ? (
                <p className="code-msg">
                  {tr(
                    `这是二进制文件（${fmtBytes(sorted.find((f) => f.path === selected)?.size ?? file.data.size)}），不能在这里预览。`,
                    `This is a binary file (${fmtBytes(sorted.find((f) => f.path === selected)?.size ?? file.data.size)}) and can’t be previewed here.`,
                  )}
                </p>
              ) : (
                <CodeViewer content={file.data.content} path={file.data.path} />
              )
            ) : (
              <p className="code-msg">{tr('选一个文件看内容', 'Pick a file to view it')}</p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
