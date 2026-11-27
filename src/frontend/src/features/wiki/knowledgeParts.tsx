import type { ReactNode } from 'react';
import { Icon } from '../../components/ui/Icon';
import { clickable } from '../../lib/a11y';
import { tr } from '../../lib/i18n';
import './knowledge.css';

/* ============================================================
   「知识」子视图共用的几块：详情里的一节、论文链接列表、窄屏返回按钮。
   样子见 knowledge.css；列表行和详情头直接用论文的 .pl-row / .pd-*。
   ============================================================ */

/** 详情里的一节：小标题（可带数量）+ 内容。 */
export function KnSection({ title, count, children }: { title: string; count?: number; children: ReactNode }) {
  return (
    <section className="kn-sec">
      <h3 className="kn-sec-h">
        {title}
        {count !== undefined && <span className="kn-sec-count">{count}</span>}
      </h3>
      {children}
    </section>
  );
}

export interface KnLinkItem {
  id: string;
  title: string;
  meta?: string | number | null;
}

/** 一行一篇的论文链接：标题 + 年份。 */
export function KnLinks({ items, onOpen, testId }: { items: KnLinkItem[]; onOpen: (id: string) => void; testId?: string }) {
  return (
    <ul className="kn-links" data-testid={testId}>
      {items.map((it) => (
        <li key={it.id}>
          <button type="button" className="kn-link" title={it.title} onClick={() => onOpen(it.id)}>
            <span className="kn-link-title">{it.title}</span>
            {it.meta !== undefined && it.meta !== null && it.meta !== '' && <span className="kn-link-meta">{it.meta}</span>}
          </button>
        </li>
      ))}
    </ul>
  );
}

/** 窄屏时详情顶上的「返回列表」（宽屏隐藏，见 .lib-back）。 */
export function KnBack({ onBack }: { onBack: () => void }) {
  return (
    <button type="button" className="btn btn-plain sm lib-back" onClick={onBack}>
      <Icon name="chevron" size={12} style={{ transform: 'rotate(180deg)' }} />
      {tr('返回列表', 'Back to the list')}
    </button>
  );
}

/** 一行安静的筛选（和论文列表的「全部 / 有解读 / 已星标」同一个样子）。 */
export function KnQuietTabs<K extends string>({
  options,
  value,
  onChange,
  label,
}: {
  options: { v: K; label: string; count?: number }[];
  value: K;
  onChange: (v: K) => void;
  label: string;
}) {
  return (
    <div className="pl-quiet-tabs" role="tablist" aria-label={label}>
      {options.map((o) => (
        <button
          key={o.v}
          type="button"
          role="tab"
          aria-selected={value === o.v}
          className={'pl-qtab' + (value === o.v ? ' is-on' : '')}
          onClick={() => onChange(o.v)}
        >
          {o.label}
          {o.count !== undefined && <span className="lw-count">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}

/** 句子里的链接（长标题会跟着文字折行；<button> 做不到，Chrome 里它总是 inline-block）。 */
export function KnInlineLink({ children, onOpen, title }: { children: ReactNode; onOpen: () => void; title?: string }) {
  return (
    <span className="kn-word kn-inline" title={title} {...clickable(onOpen)}>
      {children}
    </span>
  );
}
