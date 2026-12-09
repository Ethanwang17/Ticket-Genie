// Supabase reports a failed or expired magic link by redirecting to the
// callback URL with error parameters in the hash (or query for some flows).

export function parseAuthCallback(location) {
  const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
  const query = new URLSearchParams(location.search);
  const get = (name) => hash.get(name) ?? query.get(name);

  const error = get('error');
  const errorCode = get('error_code');
  const description = get('error_description') || '';
  const hasTokens = hash.has('access_token') || hash.has('refresh_token');

  if (!error && !errorCode) return { error: null, hasTokens };
  const expired = errorCode === 'otp_expired' || /expired|invalid/i.test(description);
  return { error: expired ? 'expired' : 'link_error', hasTokens };
}

// Remove auth parameters so tokens and errors never linger in the address bar.
export function cleanAuthUrl(location, history) {
  const query = new URLSearchParams(location.search);
  for (const name of ['error', 'error_code', 'error_description', 'code']) query.delete(name);
  const search = query.toString();
  const url = location.pathname + (search ? `?${search}` : '');
  history.replaceState(history.state, '', url);
}
