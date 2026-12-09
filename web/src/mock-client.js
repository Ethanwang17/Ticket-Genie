// Synthetic stand-in for the Supabase client, used only by `npm run dev:mock`
// and tests. It mirrors the response shapes of supabase-js and the v1 RPC
// contract. Pick a scenario with ?scenario=<name>.
//
// Scenarios: default, empty, flaky (first list fails), down (list always
// fails), denied (inactive recipient), unmute-error (first unmute fails),
// expired-session (list returns a JWT error), slow.
const SESSION_KEY = 'tg-mock-session';

export function syntheticMutes() {
  return [
    { site: 'houseseats', show_id: '4012', show_name: 'Synthetic Comedy Night', muted_at: '2026-12-08T18:20:00Z' },
    { site: 'fillaseat', show_id: '88231', show_name: 'Example Orchestra: Winter Program', muted_at: '2026-12-07T02:05:00Z' },
    { site: 'houseseats', show_id: '3977', show_name: null, muted_at: '2026-12-05T21:45:00Z' },
    { site: 'fillaseat', show_id: '4012', show_name: 'Test Improv Showcase (same ID, other site)', muted_at: '2026-12-01T16:00:00Z' },
  ];
}

const postgrestError = (status, code, message) => ({
  data: null, status, error: { code, message, details: null, hint: null },
});

export function createMockClient({ scenario = 'default', storage, location, delayMs } = {}) {
  const delay = delayMs ?? (scenario === 'slow' ? 1500 : 250);
  const wait = () => new Promise((resolve) => setTimeout(resolve, delay));
  let mutes = scenario === 'empty' ? [] : syntheticMutes();
  let listCalls = 0;
  let unmuteCalls = 0;
  const listeners = new Set();

  const readSession = () => {
    try { return JSON.parse(storage?.getItem(SESSION_KEY) || 'null'); } catch { return null; }
  };
  const writeSession = (session) => {
    try {
      if (session) storage?.setItem(SESSION_KEY, JSON.stringify(session));
      else storage?.removeItem(SESSION_KEY);
    } catch { /* storage unavailable */ }
  };
  const emit = (event, session) => listeners.forEach((fn) => fn(event, session));

  const auth = {
    async getSession() {
      await wait();
      return { data: { session: readSession() }, error: null };
    },
    async exchangeCodeForSession(code) {
      await wait();
      if (code !== 'mock-pocket-id') return { data: { session: null }, error: new Error('Invalid test code') };
      const session = { user: { email: 'invitee@example.test' } };
      writeSession(session);
      return { data: { session }, error: null };
    },
    onAuthStateChange(fn) {
      listeners.add(fn);
      return { data: { subscription: { unsubscribe: () => listeners.delete(fn) } } };
    },
    async signInWithOAuth({ provider, options }) {
      await wait();
      if (provider !== 'custom:pocket-id') throw new Error('mock requires Pocket ID');
      if (scenario === 'signin-error') {
        return { data: {}, error: new Error('Synthetic sign-in failure') };
      }
      const redirect = new URL(options.redirectTo);
      if (scenario !== 'default') redirect.searchParams.set('scenario', scenario);
      if (scenario === 'cancelled') redirect.searchParams.set('error', 'access_denied');
      else redirect.searchParams.set('code', 'mock-pocket-id');
      location?.assign?.(redirect.href);
      return { data: { provider, url: redirect.href }, error: null };
    },
    async signOut() {
      writeSession(null);
      emit('SIGNED_OUT', null);
      return { error: null };
    },
  };

  async function rpc(name, args) {
    await wait();
    if (!readSession()) return postgrestError(401, 'PGRST301', 'JWT expired');
    if (scenario === 'denied') return postgrestError(403, '42501', 'No active recipient');
    if (scenario === 'expired-session') return postgrestError(401, 'PGRST301', 'JWT expired');
    if (name === 'list_my_mutes') {
      listCalls += 1;
      if (scenario === 'down' || (scenario === 'flaky' && listCalls === 1)) {
        return postgrestError(503, 'PGRST002', 'Could not query the database');
      }
      const rows = [...mutes].sort((a, b) => b.muted_at.localeCompare(a.muted_at));
      return { data: rows, error: null, status: 200 };
    }
    if (name === 'unmute_my_show') {
      unmuteCalls += 1;
      if (scenario === 'unmute-error' && unmuteCalls === 1) {
        return postgrestError(500, 'XX000', 'Synthetic failure');
      }
      mutes = mutes.filter((m) => !(m.site === args.p_site && m.show_id === args.p_show_id));
      return { data: null, error: null, status: 204 };
    }
    return postgrestError(404, 'PGRST202', `Unknown function ${name}`);
  }

  return { auth, rpc };
}
