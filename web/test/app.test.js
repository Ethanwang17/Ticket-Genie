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

  it('requests a magic link for existing users only and shows the sent state', async () => {
    const spy = vi.spyOn(client.auth, 'signInWithOtp');
    const { root, app } = mount({ client });
    await app.start();
    expect(text(root)).toContain('Sign in');
    root.querySelector('#email').value = 'invitee@example.test';
    root.querySelector('#email').dispatchEvent(new Event('input'));
    root.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(spy).toHaveBeenCalledWith({
      email: 'invitee@example.test',
      options: { shouldCreateUser: false, emailRedirectTo: config.redirectUrl },
    });
    expect(text(root)).toContain('Check your email');
    expect(text(root)).not.toContain('Open synthetic magic link');
  });

  it('shows the same confirmation for invited and uninvited addresses', async () => {
    const screen = async (email) => {
      const { root, app } = mount({ client });
      await app.start();
      root.querySelector('#email').value = email;
      root.querySelector('#email').dispatchEvent(new Event('input'));
      root.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }));
      await settle();
      return text(root).replace(email, '<email>');
    };
    const invited = await screen('invitee@example.test');
    const uninvited = await screen('uninvited@example.test');
    expect(invited).toContain('Check your email');
    expect(uninvited).toBe(invited);
  });

  it.each([
    ['ratelimit@example.test', 'Too many sign-in links'],
    ['not-an-email', 'Enter a valid email'],
  ])('shows an actionable error for %s', async (email, message) => {
    const { root, app } = mount({ client });
    await app.start();
    root.querySelector('#email').value = email;
    root.querySelector('#email').dispatchEvent(new Event('input'));
    root.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(text(root)).toContain(message);
    expect(root.querySelector('#email').value).toBe(email);
  });

  it('shows a retryable error when sending throws', async () => {
    client.auth.signInWithOtp = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));
    const { root, app } = mount({ client });
    await app.start();
    root.querySelector('#email').value = 'invitee@example.test';
    root.querySelector('#email').dispatchEvent(new Event('input'));
    root.querySelector('form').dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(text(root)).toContain("Couldn't send the link");
    expect(button(root, 'Email me').disabled).toBe(false);
  });

  it('handles an expired magic-link callback and cleans the URL', async () => {
    const { root, app, history } = mount({
      client,
      href: 'https://tg.example.test/#error=access_denied&error_code=otp_expired&error_description=Email+link+is+invalid+or+has+expired',
    });
    await app.start();
    expect(text(root)).toContain('expired or was already used');
    expect(history.replaceState).toHaveBeenCalledWith(null, '', '/');
  });

  it('treats a callback whose session could not be established as a link error', async () => {
    client.auth.getSession = vi.fn().mockResolvedValue({ data: { session: null }, error: { message: 'bad' } });
    const { root, app } = mount({ client, href: 'https://tg.example.test/#access_token=x&refresh_token=y' });
    await app.start();
    expect(text(root)).toContain("didn't work");
  });

  it('signs in from a successful callback', async () => {
    const storage = memoryStorage();
    const mock = createMockClient({ storage, delayMs: 0, location: fakeLocation('https://tg.example.test/#mock_token=1') });
    const { root, app } = mount({ client: mock, href: 'https://tg.example.test/#mock_token=1' });
    await app.start();
    await settle();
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

  it('parses callback errors from hash or query', () => {
    expect(parseAuthCallback(fakeLocation('https://x.test/?error=access_denied&error_code=otp_expired')).error).toBe('expired');
    expect(parseAuthCallback(fakeLocation('https://x.test/#error=server_error&error_description=Oops')).error).toBe('link_error');
    expect(parseAuthCallback(fakeLocation('https://x.test/')).error).toBeNull();
  });

  it('classifies errors', () => {
    expect(classifySignInError({ status: 422, code: 'otp_disabled' })).toBe('not_invited');
    expect(classifySignInError({ status: 400, message: 'Signups not allowed for otp' })).toBe('not_invited');
    expect(classifySignInError({ status: 429 })).toBe('rate_limited');
    expect(classifySignInError({ status: 0, message: 'Failed to fetch' })).toBe('unavailable');
    expect(classifyRpcError({ code: '42501' })).toBe('denied');
    expect(classifyRpcError({ code: 'PGRST301' })).toBe('session');
    expect(classifyRpcError({ message: 'Failed to fetch' })).toBe('unavailable');
  });

  it('accepts only publishable keys', () => {
    const loc = fakeLocation('https://tg.example.test/app/');
    const ok = readConfig({ VITE_SUPABASE_URL: 'https://p.supabase.co', VITE_SUPABASE_PUBLISHABLE_KEY: 'sb_publishable_abc' }, loc);
    expect(ok.redirectUrl).toBe('https://tg.example.test/app/');
    for (const key of ['sb_secret_abc', 'eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.x', '']) {
      expect(() => readConfig({ VITE_SUPABASE_URL: 'https://p.supabase.co', VITE_SUPABASE_PUBLISHABLE_KEY: key }, loc)).toThrow(ConfigError);
    }
  });
});
