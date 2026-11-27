import { useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { Icon } from '../../components/ui/Icon';
import { EmptyState, LoadingState } from '../../components/ui/EmptyState';
import { Markdown } from '../../lib/markdown';
import { fmtTime } from '../../lib/format';
import { api, type NoteWithPaper } from '../../lib/api';
import { tr } from '../../lib/i18n';
import { SearchInput, useDebounced } from './shared';
import { readerFrom } from '../reading/shared';
import './knowledge.css';

/* ============================================================
   我的笔记：这个文献库里写过的全部笔记，一列；每条前面是论文，点它去阅读页。
   ============================================================ */

const PAGE_SIZE = 20;

function NoteItem({ note, onOpenPaper }: { note: NoteWithPaper; onOpenPaper: () => void }) {
  const edited = note.updated_at && note.updated_at !== note.created_at;
  return (
    <div className="kn-note-item" data-testid="note-item">
      <div className="kn-note-head">
        <button type="button" className="kn-word" title={tr('在阅读页打开', 'Open in the reader')} onClick={onOpenPaper}>
          {note.paper_title}
        </button>
        <span className="kn-note-time">
          {fmtTime(note.created_at)}
          {edited ? tr(' · 改过', ' · edited') : ''}
        </span>
      </div>
      <Markdown source={note.content} />
    </div>
  );
}

export function NotesTab({ pid, libraryId }: { pid?: string; libraryId?: string }) {
  const navigate = useNavigate();
  const location = useLocation();
  const scopeId = libraryId ?? pid ?? '';
  const [qInput, setQInput] = useState('');
  const q = useDebounced(qInput.trim());
  const [page, setPage] = useState(1);

  // 搜索词变化时回到第一页
  useEffect(() => {
    setPage(1);
  }, [q]);

  const notesQuery = useQuery({
    queryKey: ['project-notes', scopeId, q, page],
    queryFn: () =>
      libraryId
        ? api.listLibraryNotes(libraryId, { q: q || undefined, page, size: PAGE_SIZE })
        : api.listProjectNotes(scopeId, { q: q || undefined, page, size: PAGE_SIZE }),
    retry: false,
    placeholderData: keepPreviousData,
  });

  const data = notesQuery.data;
  const notes = data?.items ?? [];
  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.size)) : 1;

  return (
    <div style={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
      {/* —— 搜索 —— */}
      <div className="kn-tools" style={{ paddingBottom: 12 }}>
        <div className="kn-search" style={{ maxWidth: 712, margin: '0 auto' }}>
          <SearchInput value={qInput} onChange={setQInput} placeholder={tr('搜索笔记', 'Search notes')} />
          {data && data.total > 0 && (
            <span className="pd-fact-note" style={{ flexShrink: 0 }}>
              {tr(`共 ${data.total} 条`, data.total === 1 ? '1 note' : `${data.total} notes`)}
            </span>
          )}
        </div>
      </div>
      {/* —— 列表：一列，笔记前面是论文 —— */}
      <div className="scroll" style={{ flex: 1, overflowY: 'auto' }} data-testid="notes-list">
        {notesQuery.isLoading ? (
          <LoadingState rows={4} />
        ) : notesQuery.isError ? (
          <EmptyState
            compact
            icon="x"
            title={tr('无法加载笔记', 'Couldn’t load notes')}
            desc={tr('请确认本机引擎正在运行。', 'Check that the local engine is running.')}
          />
        ) : notes.length === 0 ? (
          <EmptyState
            compact
            icon="pen"
            title={q ? tr('没有匹配的笔记', 'No matching notes') : tr('还没有笔记', 'No notes yet')}
            desc={
              q
                ? undefined
                : tr(
                    '读论文时在「笔记」里写下的内容会汇总在这里。',
                    'Notes you write while reading a paper collect here.',
                  )
            }
          />
        ) : (
          <div className="kn-col">
            {notes.map((n) => (
              <NoteItem
                key={n.id}
                note={n}
                onOpenPaper={() => navigate(`/papers/${n.paper_id}/read`, { state: readerFrom(location, 'wiki') })}
              />
            ))}
          </div>
        )}
      </div>
      {/* —— 分页 —— */}
      {data && data.total > PAGE_SIZE && (
        <div
          className="row gap12"
          style={{
            padding: '10px 16px',
            borderTop: '0.5px solid var(--border)',
            justifyContent: 'center',
            flexShrink: 0,
          }}
        >
          <button className="btn btn-ghost sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            <Icon name="chevron" size={12} style={{ transform: 'rotate(180deg)' }} />
            {tr('上一页', 'Previous')}
          </button>
          <span style={{ fontSize: 'var(--fs-sm)', color: 'var(--text-3)' }}>
            {tr(`第 ${page} / ${totalPages} 页`, `Page ${page} / ${totalPages}`)}
          </span>
          <button
            className="btn btn-ghost sm"
            disabled={page >= totalPages}
            onClick={() => setPage((p) => p + 1)}
          >
            {tr('下一页', 'Next')}
            <Icon name="chevron" size={12} />
          </button>
        </div>
      )}
    </div>
  );
}
