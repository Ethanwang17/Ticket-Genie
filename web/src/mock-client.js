// Synthetic stand-in for the Supabase client, used only by `npm run dev:mock`
// and tests. It mirrors the response shapes of supabase-js and the v1 RPC
// contract. Pick a scenario with ?scenario=<name>.
//
// Scenarios: default, empty, flaky (first list fails), down (list always
// fails), denied (inactive recipient), unmute-error (first unmute fails),
// expired-session (list returns a JWT error), slow.
// Sign-in: an email containing "uninvited" is rejected like an account that
// does not exist; "ratelimit" returns a 429.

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
      if (location && /(^#|&)mock_token=/.test(location.hash)) {
        writeSession({ access_token: 'synthetic', user: { email: storage?.getItem('tg-mock-email') || 'invitee@example.test' } });
      }
      return { data: { session: readSession() }, error: null };
    },
    onAuthStateChange(fn) {
      listeners.add(fn);
      return { data: { subscription: { unsubscribe: () => listeners.delete(fn) } } };
    },
    async signInWithOtp({ email, options }) {
      await wait();
      if (options?.shouldCreateUser !== false) throw new Error('mock requires shouldCreateUser: false');
      if (/ratelimit/i.test(email)) {
        return { data: {}, error: { status: 429, code: 'over_email_send_rate_limit', message: 'email rate limit exceeded' } };
      }
      if (/uninvited/i.test(email)) {
        return { data: {}, error: { status: 422, code: 'otp_disabled', message: 'Signups not allowed for otp' } };
      }
      try { storage?.setItem('tg-mock-email', email); } catch { /* ignore */ }
      return { data: {}, error: null };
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

// Shown on the "Check your email" screen in mock mode in place of a real email.
export function renderMockLinks() {
  const box = document.createElement('div');
  box.className = 'mock-links';
  const note = Object.assign(document.createElement('p'), { className: 'muted', textContent: 'Mock mode: no email is sent.' });
  const ok = Object.assign(document.createElement('a'), { href: '#mock_token=synthetic', textContent: 'Open synthetic magic link' });
  const expired = Object.assign(document.createElement('a'), {
    href: '#error=access_denied&error_code=otp_expired&error_description=Email+link+is+invalid+or+has+expired',
    textContent: 'Open expired link',
  });
  box.append(note, ok, expired);
  return box;
}
