import { afterEach, describe, expect, it, vi } from 'vitest';
import { request, withLangParam } from '../api';
import { setLang } from '../i18n';

/* 引擎写的句子按请求语言渲染（#871）。界面语言必须显式带上：不带的话浏览器按系统语言填，
   英文系统上用中文界面的人就会拿到英文的引擎文案。 */

afterEach(() => {
  vi.unstubAllGlobals();
  setLang('zh');
});

describe('UI language on requests', () => {
  it('sends Accept-Language with the current UI language, and follows a switch', async () => {
    const seen: string[] = [];
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
      seen.push(new Headers(init.headers).get('Accept-Language') ?? '');
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    setLang('zh');
    await request('/voyages');
    setLang('en');
    await request('/voyages');
    expect(seen).toEqual(['zh', 'en']);
  });

  it('keeps a caller’s explicit language', async () => {
    let got = '';
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
      got = new Headers(init.headers).get('Accept-Language') ?? '';
      return new Response('{}', { status: 200 });
    });
    setLang('en');
    await request('/x', { headers: { 'Accept-Language': 'zh' } });
    expect(got).toBe('zh');
  });

  it('puts lang on stream and socket paths once', () => {
    setLang('en');
    expect(withLangParam('/voyages/1/events')).toBe('/voyages/1/events?lang=en');
    expect(withLangParam('/ws/notifications?token=t')).toBe('/ws/notifications?token=t&lang=en');
    expect(withLangParam('/x?lang=zh')).toBe('/x?lang=zh');
  });
});
