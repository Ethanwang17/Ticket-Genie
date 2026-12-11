import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createApp, groupMutes } from '../src/app.js';
import { parseAuthCallback } from '../src/auth-url.js';
import { classifyRpcError, classifySignInError } from '../src/errors.js';
import { readConfig, ConfigError } from '../src/config.js';
import { createMockClient, syntheticMutes } from '../src/mock-client.js';

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
async function settle() {
  for (let i = 0; i < 5; i += 1) await flush();
}

function memoryStorage() {
  const data = new Map();
  return {
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => data.set(k, String(v)),
    removeItem: (k) => data.delete(k),
  };
}

function fakeLocation(href) {
  const url = new URL(href);
  return { origin: url.origin, pathname: url.pathname, search: url.search, hash: url.hash };
}

function fakeHistory(location) {
  return {
    state: null,
    replaceState: vi.fn((_s, _t, url) => {
      const next = new URL(url, location.origin);
      location.pathname = next.pathname;
      location.search = next.search;
      location.hash = next.hash;
    }),
  };
}

const config = { mode: 'live', redirectUrl: 'https://tg.example.test/' };

function mount({ client, href = 'https://tg.example.test/' }) {
  const root = document.createElement('main');
  document.body.replaceChildren(root);
  const location = fakeLocation(href);
  const history = fakeHistory(location);
  const app = createApp({ root, client, config, location, history });
  return { root, app, location, history };
}

const text = (root) => root.textContent.replace(/\s+/g, ' ');
const button = (root, label) => [...root.querySelectorAll('button')].find((b) => b.textContent.includes(label));

function signedInMock(scenario = 'default') {
  const storage = memoryStorage();
  storage.setItem('tg-mock-session', JSON.stringify({ user: { email: 'invitee@example.test' } }));
  return createMockClient({ scenario, storage, delayMs: 0 });
}

describe('sign-in', () => {
  let client;
  beforeEach(() => {
    client = createMockClient({ storage: memoryStorage(), delayMs: 0 });
  });

  it('starts Pocket ID OAuth with the configured callback and waits for navigation', async () => {
    const spy = vi.spyOn(client.auth, 'signInWithOAuth');
    const { root, app } = mount({ client });
    await app.start();
    expect(root.querySelector('input')).toBeNull();
    button(root, 'Sign in with Pocket ID').click();
    await settle();
    expect(spy).toHaveBeenCalledWith({
      provider: 'custom:pocket-id',
      options: { redirectTo: config.redirectUrl },
    });
    expect(button(root, 'Opening Pocket ID').disabled).toBe(true);
  });

  it('shows a retryable error when starting OAuth throws', async () => {
    client.auth.signInWithOAuth = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));
    const { root, app } = mount({ client });
    await app.start();
    button(root, 'Sign in with Pocket ID').click();
    await settle();
    expect(text(root)).toContain("Couldn't open Pocket ID");
    expect(button(root, 'Sign in with Pocket ID').disabled).toBe(false);
  });

  it('handles a cancelled callback and preserves unrelated settings', async () => {
    const { root, app, history } = mount({
      client, href: 'https://tg.example.test/?error=access_denied&error_description=cancelled&scenario=cancelled',
    });
    const exchange = vi.spyOn(client.auth, 'exchangeCodeForSession');
    await app.start();
    expect(text(root)).toContain("Pocket ID sign-in didn't complete");
    expect(history.replaceState).toHaveBeenCalledWith(null, '', '/?scenario=cancelled');
    expect(exchange).not.toHaveBeenCalled();
  });

  it('reports an unsuccessful PKCE exchange and removes the code', async () => {
    const { root, app, history } = mount({ client, href: 'https://tg.example.test/?code=invalid' });
    await app.start();
    expect(text(root)).toContain("Pocket ID sign-in didn't complete");
    expect(history.replaceState).toHaveBeenCalledWith(null, '', '/');
  });

  it('exchanges a successful callback exactly once before loading mutes', async () => {
    const { root, app, history } = mount({ client, href: 'https://tg.example.test/?code=mock-pocket-id' });
    const exchange = vi.spyOn(client.auth, 'exchangeCodeForSession');
    const rpc = vi.spyOn(client, 'rpc');
    await app.start();
    await settle();
    expect(exchange).toHaveBeenCalledExactlyOnceWith('mock-pocket-id');
    expect(history.replaceState).toHaveBeenCalledWith(null, '', '/');
    expect(rpc).toHaveBeenCalledWith('list_my_mutes', undefined);
    expect(text(root)).toContain('Muted shows');
  });

});

describe('mute list', () => {
  it('lists mutes grouped by site with a fallback to show ID', async () => {
    const { root, app } = mount({ client: signedInMock() });
    await app.start();
    await settle();
    const headings = [...root.querySelectorAll('h2')].map((el) => el.textContent);
    expect(headings).toEqual(['House Seats (2)', 'Fill A Seat (2)']);
    expect(text(root)).toContain('Show ID 3977');
    expect(text(root)).toContain('Signed in as invitee@example.test');
  });

  it('shows the empty state', async () => {
    const { root, app } = mount({ client: signedInMock('empty') });
    await app.start();
    await settle();
    expect(text(root)).toContain('No muted shows');
  });

  it('shows the unavailable state and recovers on retry', async () => {
    const { root, app } = mount({ client: signedInMock('flaky') });
    await app.start();
    await settle();
    expect(text(root)).toContain("Couldn't load your muted shows");
    button(root, 'Try again').click();
    await settle();
    expect(root.querySelectorAll('li.mute')).toHaveLength(4);
  });

  it('shows the denied state for an inactive or unmapped account', async () => {
    const { root, app } = mount({ client: signedInMock('denied') });
    await app.start();
    await settle();
    expect(text(root)).toContain("doesn't have access to mute settings");
    expect(button(root, 'Sign out')).toBeTruthy();
  });

  it('returns to sign-in when the session is rejected', async () => {
    const { root, app } = mount({ client: signedInMock('expired-session') });
    await app.start();
    await settle();
    expect(text(root)).toContain('Your session ended');
  });

  it('unmutes with the exact RPC contract and refreshes the list', async () => {
    const client = signedInMock();
    const rpc = vi.spyOn(client, 'rpc');
    const { root, app } = mount({ client });
    await app.start();
    await settle();
    button(root, 'Unmute').click(); // first row: newest House Seats mute
    expect(button(root, 'Unmuting')).toBeTruthy();
    await settle();
    expect(rpc).toHaveBeenCalledWith('unmute_my_show', { p_site: 'houseseats', p_show_id: '4012' });
    expect(rpc.mock.calls.filter(([name]) => name === 'list_my_mutes')).toHaveLength(2);
    expect(root.querySelectorAll('li.mute')).toHaveLength(3);
    expect(root.querySelector('[role="status"]').textContent)
      .toBe("Unmuted Synthetic Comedy Night. You'll get its future alerts again.");
    // Same show ID on the other site stays muted.
    expect(text(root)).toContain('Test Improv Showcase');
  });

  it('shows a row error when unmute fails and allows retry', async () => {
    const { root, app } = mount({ client: signedInMock('unmute-error') });
    await app.start();
    await settle();
    button(root, 'Unmute').click();
    await settle();
    expect(text(root)).toContain("Couldn't unmute");
    expect(text(root)).not.toContain('Unmuted');
    expect(root.querySelectorAll('li.mute')).toHaveLength(4);
    button(root, 'Unmute').click();
    await settle();
    expect(root.querySelectorAll('li.mute')).toHaveLength(3);
    expect(text(root)).not.toContain("Couldn't unmute");
  });

  it('signs out', async () => {
    const client = signedInMock();
    const signOut = vi.spyOn(client.auth, 'signOut');
    const { root, app } = mount({ client });
    await app.start();
    await settle();
    button(root, 'Sign out').click();
    await settle();
    expect(signOut).toHaveBeenCalledWith({ scope: 'local' });
    expect(text(root)).toContain("You're signed out");
  });

  it('renders show names as text, not HTML', async () => {
    const client = signedInMock();
    client.rpc = vi.fn().mockResolvedValue({
      data: [{ site: 'houseseats', show_id: '1', show_name: '<img src=x onerror=alert(1)>', muted_at: '2026-12-01T00:00:00Z' }],
      error: null,
    });
    const { root, app } = mount({ client });
    await app.start();
    await settle();
    expect(root.querySelector('img')).toBeNull();
    expect(text(root)).toContain('<img src=x');
  });
});

describe('helpers', () => {
  it('groups unknown sites after known ones', () => {
    const groups = groupMutes([...syntheticMutes(), { site: 'other', show_id: '1', show_name: null, muted_at: '' }]);
    expect(groups.map((g) => g.site)).toEqual(['houseseats', 'fillaseat', 'other']);
  });

  it('parses OAuth callback data from the query and hash', () => {
    expect(parseAuthCallback(fakeLocation('https://x.test/?code=abc'))).toEqual({
      code: 'abc', error: false, hasCredentials: true,
    });
    expect(parseAuthCallback(fakeLocation('https://x.test/#error=server_error')).error).toBe(true);
    expect(parseAuthCallback(fakeLocation('https://x.test/')).error).toBe(false);
  });

  it('classifies errors', () => {
    expect(classifySignInError({ status: 429 })).toBe('rate_limited');
    expect(classifySignInError({ status: 0, message: 'Failed to fetch' })).toBe('unavailable');
    expect(classifyRpcError({ code: '42501' })).toBe('denied');
    expect(classifyRpcError({ code: 'PGRST301' })).toBe('session');
    expect(classifyRpcError({ message: 'Failed to fetch' })).toBe('unavailable');
  });

  it('accepts only publishable keys', () => {
    const loc = fakeLocation('https://ticketgenie.ethanw.dev/');
    const ok = readConfig({ VITE_SUPABASE_URL: 'https://p.supabase.co', VITE_SUPABASE_PUBLISHABLE_KEY: 'sb_publishable_abc' }, loc);
    expect(ok.redirectUrl).toBe('https://ticketgenie.ethanw.dev/');
    for (const key of ['sb_secret_abc', 'eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.x', '']) {
      expect(() => readConfig({ VITE_SUPABASE_URL: 'https://p.supabase.co', VITE_SUPABASE_PUBLISHABLE_KEY: key }, loc)).toThrow(ConfigError);
    }
  });
  it('requires the app origin for a PKCE callback and allows loopback for testing', () => {
    const env = { VITE_SUPABASE_URL: 'https://p.supabase.co', VITE_SUPABASE_PUBLISHABLE_KEY: 'sb_publishable_abc' };
    const local = fakeLocation('http://127.0.0.1:5173/');
    expect(() => readConfig(env, local)).toThrow(ConfigError);
    expect(() => readConfig({ ...env, VITE_AUTH_REDIRECT_URL: 'javascript:alert(1)' }, local)).toThrow(ConfigError);
    expect(readConfig({ ...env, VITE_AUTH_REDIRECT_URL: local.origin + '/' }, local).redirectUrl).toBe(local.origin + '/');
  });

});
