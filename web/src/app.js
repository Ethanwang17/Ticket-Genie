import { cleanAuthUrl, parseAuthCallback } from './auth-url.js';
import { classifyRpcError, classifySignInError } from './errors.js';

export const SITE_LABELS = { houseseats: 'House Seats', fillaseat: 'Fill A Seat' };
const SITE_ORDER = ['houseseats', 'fillaseat'];

const NOTICES = {
  expired: { tone: 'error', text: 'That sign-in link has expired or was already used. Send yourself a new one.' },
  link_error: { tone: 'error', text: "That sign-in link didn't work. Send yourself a new one." },
  session_expired: { tone: 'info', text: 'Your session ended. Sign in again.' },
  signed_out: { tone: 'info', text: "You're signed out." },
  not_invited: { tone: 'error', text: "That email doesn't have access. Use the address your invite was sent to." },
  rate_limited: { tone: 'error', text: 'Too many sign-in links requested. Wait a minute, then try again.' },
  invalid_email: { tone: 'error', text: 'Enter a valid email address.' },
  unavailable: { tone: 'error', text: "Couldn't send the link. Check your connection and try again." },
};

export function groupMutes(rows) {
  const groups = new Map();
  for (const row of rows) {
    if (!groups.has(row.site)) groups.set(row.site, []);
    groups.get(row.site).push(row);
  }
  const rank = (site) => (SITE_ORDER.includes(site) ? SITE_ORDER.indexOf(site) : SITE_ORDER.length);
  return [...groups.entries()]
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([site, items]) => ({ site, label: SITE_LABELS[site] || site, items }));
}

export function formatMutedAt(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2).toLowerCase(), value);
    else if (key === 'class') el.className = value;
    else if (key in el && key !== 'list') el[key] = value;
    else el.setAttribute(key, value === true ? '' : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const rowKey = (row) => `${row.site}\u0000${row.show_id}`;

// `sentExtras` lets mock mode add local-only links without shipping them in live builds.
export function createApp({
  root, client, config, location = window.location, history = window.history, sentExtras = null,
}) {
  let state = { view: 'booting' };
  let lastView = null;
  let loadSeq = 0;

  function set(patch) {
    state = { ...state, ...patch };
    render();
  }

  function render() {
    const viewChanged = state.view !== lastView;
    lastView = state.view;
    root.replaceChildren(renderView());
    root.setAttribute('aria-busy', String(state.view === 'booting' || state.status === 'loading'));
    if (viewChanged) root.querySelector('h1, h2')?.focus({ preventScroll: true });
  }

  function renderView() {
    switch (state.view) {
      case 'booting':
        return h('section', { class: 'card center' }, h('p', { class: 'muted' }, 'Loading…'));
      case 'signin':
        return renderSignIn();
      case 'sent':
        return renderSent();
      case 'mutes':
        return renderMutes();
      default:
        return h('p', {}, 'Something went wrong.');
    }
  }

  function notice(key) {
    if (!key) return null;
    const { tone, text } = NOTICES[key];
    return h('p', { class: `notice ${tone}`, role: tone === 'error' ? 'alert' : 'status' }, text);
  }

  function renderSignIn() {
    const input = h('input', {
      id: 'email', type: 'email', name: 'email', autocomplete: 'email', inputmode: 'email',
      required: true, value: state.email || '', disabled: state.sending,
      oninput: (e) => { state.email = e.target.value; },
    });
    return h('section', { class: 'card' },
      h('h1', { tabindex: '-1' }, 'Sign in'),
      h('p', { class: 'muted' }, "We'll email you a sign-in link. Use the address your invite was sent to."),
      notice(state.notice),
      h('form', { onsubmit: onSignIn, novalidate: true },
        h('label', { for: 'email' }, 'Email'),
        input,
        h('button', { type: 'submit', class: 'primary', disabled: state.sending },
          state.sending ? 'Sending…' : 'Email me a sign-in link')));
  }

  function renderSent() {
    return h('section', { class: 'card' },
      h('h1', { tabindex: '-1' }, 'Check your email'),
      h('p', {}, 'We sent a sign-in link to ', h('strong', {}, state.email), '. Open it on this device.'),
      h('p', { class: 'muted' }, 'The link works once and expires after a short time.'),
      notice(state.notice),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'secondary', disabled: state.sending, onclick: () => sendLink() },
          state.sending ? 'Sending…' : 'Send another link'),
        h('button', { type: 'button', class: 'link', onclick: () => set({ view: 'signin', notice: null }) },
          'Use a different email')),
      sentExtras ? sentExtras() : null);
  }

  function renderMutes() {
    const header = h('div', { class: 'account' },
      h('span', { class: 'muted' }, state.userEmail ? `Signed in as ${state.userEmail}` : 'Signed in'),
      h('button', { type: 'button', class: 'link', onclick: onSignOut, disabled: state.signingOut }, 'Sign out'));

    let body;
    if (state.status === 'loading') {
      body = h('p', { class: 'muted center', role: 'status' }, 'Loading your muted shows…');
    } else if (state.status === 'denied') {
      body = h('div', { class: 'state', role: 'alert' },
        h('p', {}, "This account doesn't have access to mute settings."),
        h('p', { class: 'muted' }, 'Ask the person who invited you to check your account.'));
    } else if (state.status === 'unavailable') {
      body = h('div', { class: 'state', role: 'alert' },
        h('p', {}, "Couldn't load your muted shows."),
        h('p', { class: 'muted' }, 'Check your connection and try again.'),
        h('button', { type: 'button', class: 'primary', onclick: () => loadMutes() }, 'Try again'));
    } else if (state.rows.length === 0) {
      body = h('div', { class: 'state' },
        h('p', {}, 'No muted shows.'),
        h('p', { class: 'muted' }, 'When you tap Mute on an alert, the show appears here so you can undo it.'));
    } else {
      body = groupMutes(state.rows).map(renderGroup);
    }

    return h('section', {},
      header,
      h('h1', { tabindex: '-1' }, 'Muted shows'),
      h('p', { class: 'muted' }, 'You get no alerts for these shows. Unmute a show to get its alerts again.'),
      body);
  }

  function renderGroup(group) {
    return h('section', { class: 'card group', 'aria-labelledby': `site-${group.site}` },
      h('h2', { id: `site-${group.site}` }, group.label, h('span', { class: 'count' }, ` (${group.items.length})`)),
      h('ul', { class: 'mutes' }, group.items.map(renderRow)));
  }

  function renderRow(row) {
    const key = rowKey(row);
    const pending = state.pending.has(key);
    const error = state.rowErrors.get(key);
    const name = row.show_name && row.show_name.trim() ? row.show_name : `Show ID ${row.show_id}`;
    const when = formatMutedAt(row.muted_at);
    return h('li', { class: 'mute' },
      h('div', { class: 'mute-text' },
        h('span', { class: 'show' }, name),
        when ? h('span', { class: 'muted small' }, `Muted ${when}`) : null,
        error ? h('span', { class: 'row-error', role: 'alert' }, error) : null),
      h('button', {
        type: 'button', class: 'secondary', disabled: pending,
        'aria-label': `Unmute ${name}`, onclick: () => onUnmute(row),
      }, pending ? 'Unmuting…' : 'Unmute'));
  }

  async function onSignIn(event) {
    event.preventDefault();
    const email = (state.email || '').trim();
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      set({ notice: 'invalid_email' });
      return;
    }
    state.email = email;
    await sendLink();
  }

  async function sendLink() {
    const fromView = state.view;
    set({ sending: true });
    let error;
    try {
      ({ error } = await client.auth.signInWithOtp({
        email: state.email,
        options: { shouldCreateUser: false, emailRedirectTo: config.redirectUrl },
      }));
    } catch (thrown) {
      error = thrown;
    }
    if (error) set({ sending: false, view: fromView, notice: classifySignInError(error) });
    else set({ sending: false, view: 'sent', notice: null });
  }

  async function rpc(name, args) {
    try {
      const { data, error, status } = await client.rpc(name, args);
      return error ? { error: { ...error, code: error.code, message: error.message, status } } : { data };
    } catch (thrown) {
      return { error: { message: String(thrown?.message || thrown) } };
    }
  }

  async function loadMutes() {
    const seq = ++loadSeq;
    set({ status: 'loading' });
    const { data, error } = await rpc('list_my_mutes');
    if (seq !== loadSeq || state.view !== 'mutes') return;
    if (error) return handleRpcError(error, () => set({ status: 'unavailable' }));
    set({ status: 'ready', rows: Array.isArray(data) ? data : [] });
  }

  async function onUnmute(row) {
    const key = rowKey(row);
    const rowErrors = new Map(state.rowErrors);
    rowErrors.delete(key);
    set({ pending: new Set(state.pending).add(key), rowErrors });
    const { error } = await rpc('unmute_my_show', { p_site: row.site, p_show_id: row.show_id });
    if (state.view !== 'mutes') return;
    const pending = new Set(state.pending);
    pending.delete(key);
    if (error) {
      state.pending = pending;
      return handleRpcError(error, () => {
        const errors = new Map(state.rowErrors).set(key, "Couldn't unmute. Try again.");
        set({ rowErrors: errors });
      });
    }
    state.pending = pending;
    await loadMutes();
  }

  function handleRpcError(error, otherwise) {
    const kind = classifyRpcError(error);
    if (kind === 'session') return endSession('session_expired');
    if (kind === 'denied') return set({ status: 'denied' });
    return otherwise();
  }

  async function endSession(noticeKey) {
    loadSeq++;
    try {
      await client.auth.signOut({ scope: 'local' });
    } catch {
      // The local session is cleared regardless; nothing else to do.
    }
    showSignIn(noticeKey);
  }

  function showSignIn(noticeKey = null) {
    set({ view: 'signin', notice: noticeKey, sending: false, signingOut: false, userEmail: null });
  }

  function showMutes(session) {
    set({
      view: 'mutes', userEmail: session.user?.email || null, rows: [],
      pending: new Set(), rowErrors: new Map(), signingOut: false,
    });
    loadMutes();
  }

  async function onSignOut() {
    set({ signingOut: true });
    await endSession('signed_out');
  }

  async function start() {
    render();
    const callback = parseAuthCallback(location);
    let session = null;
    let sessionError = null;
    try {
      const result = await client.auth.getSession();
      session = result.data?.session || null;
      sessionError = result.error || null;
    } catch (thrown) {
      sessionError = thrown;
    }
    if (callback.error || callback.hasTokens || sessionError) cleanAuthUrl(location, history);

    client.auth.onAuthStateChange((event, next) => {
      // Defer work: Supabase warns against awaiting client calls inside this callback.
      setTimeout(() => {
        if (event === 'SIGNED_OUT' && state.view === 'mutes') showSignIn('signed_out');
        else if (event === 'SIGNED_IN' && next && state.view !== 'mutes') showMutes(next);
      }, 0);
    });

    if (session) return showMutes(session);
    if (callback.error) return showSignIn(callback.error);
    if (sessionError || callback.hasTokens) return showSignIn('link_error');
    return showSignIn();
  }

  return { start, getState: () => state };
}
