import { describe, expect, it } from 'vitest';
import { monthSpan, monthsBefore, trendDefaults, trendGap } from '../graphTrends';

const today = new Date(2026, 10, 28); // 2026-11-28

describe('trend defaults', () => {
  it('opens a library of older papers by year with no time window', () => {
    // 真实快照：2017–2026，近半年只有 2026-07 一个月 —— 以前默认近半年，打开就是空图
    const months = ['2017-01', '2019-01', '2020-02', '2021-06', '2022-08', '2023-12', '2024-01', '2025-08', '2026-07'];
    expect(trendDefaults(months, today)).toEqual({ granularity: 'year', from: '' });
  });

  it('keeps the recent half year when enough months fall in it', () => {
    const months = ['2025-12', '2026-01', '2026-06', '2026-08', '2026-10', '2026-11'];
    expect(trendDefaults(months, today)).toEqual({ granularity: 'month', from: '2026-06' });
  });

  it('shows all time when the recent window would be too thin', () => {
    const months = ['2025-03', '2025-09', '2026-01', '2026-10'];
    expect(trendDefaults(months, today)).toEqual({ granularity: 'month', from: '' });
  });

  it('handles an empty library', () => {
    expect(trendDefaults([], today)).toEqual({ granularity: 'month', from: '' });
  });

  it('counts months and steps back across a year boundary', () => {
    expect(monthSpan('2024-11', '2026-01')).toBe(14);
    expect(monthsBefore(new Date(2026, 2, 31), 6)).toBe('2025-09');
  });
});

describe('trend gap reason', () => {
  it('blames the time window only when it filtered papers out', () => {
    expect(trendGap(3, 1, 20)).toBe('window');
    expect(trendGap(0, 0, 0)).toBe('no-concepts');
    expect(trendGap(3, 1, 0)).toBe('one-period');
    expect(trendGap(3, 4, 5)).toBeNull();
  });
});
