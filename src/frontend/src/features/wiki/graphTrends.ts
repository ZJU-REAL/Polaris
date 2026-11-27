/* ============================================================
   关系图「趋势」打开时的默认口径（纯函数，便于测试）。

   以前固定「按月 + 近半年」：论文多是好几年前发表的文献库，近半年只剩一两篇，
   打开就是「已解读的论文还不够」——其实是时间窗把它们筛掉了。现在：
     - 跨度超过两年、落在三个以上年份：按年看，不设时间窗；
     - 否则按月；近半年里有三个以上月份有论文才默认只看近半年。
   ============================================================ */

export type TrendGranularity = 'month' | 'year';

/** YYYY-MM 之间相差几个月（b 晚于 a 为正）。 */
export function monthSpan(a: string, b: string): number {
  const [ya, ma] = a.split('-').map(Number);
  const [yb, mb] = b.split('-').map(Number);
  return (yb! - ya!) * 12 + (mb! - ma!);
}

/** today 往前推 n 个月的 YYYY-MM。 */
export function monthsBefore(today: Date, n: number): string {
  const d = new Date(today.getFullYear(), today.getMonth(), 1);
  d.setMonth(d.getMonth() - n);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}

export const TREND_RECENT_MONTHS = 6;

/**
 * months：数据里出现过的月份（YYYY-MM，升序去重）。
 * 返回打开趋势时的粒度和起始月份（'' = 不限）。
 */
export function trendDefaults(months: string[], today: Date = new Date()): { granularity: TrendGranularity; from: string } {
  if (months.length === 0) return { granularity: 'month', from: '' };
  const first = months[0]!;
  const last = months[months.length - 1]!;
  const years = new Set(months.map((m) => m.slice(0, 4)));
  if (monthSpan(first, last) > 24 && years.size >= 3) return { granularity: 'year', from: '' };
  const cutoff = monthsBefore(today, TREND_RECENT_MONTHS);
  const recent = months.filter((m) => m >= cutoff);
  if (recent.length >= 3 && recent[0] !== first) return { granularity: 'month', from: recent[0]! };
  return { granularity: 'month', from: '' };
}

/** 画不出趋势时为什么：时间窗太窄 / 还没有带概念的论文 / 论文都在同一个时间点。 */
export type TrendGap = 'window' | 'no-concepts' | 'one-period';

export function trendGap(bandCount: number, periodCount: number, filtered: number): TrendGap | null {
  if (bandCount >= 1 && periodCount >= 2) return null;
  if (filtered > 0) return 'window';
  if (bandCount === 0) return 'no-concepts';
  return 'one-period';
}
