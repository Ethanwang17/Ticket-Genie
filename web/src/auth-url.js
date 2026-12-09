// Read the PKCE code before cleaning callback data from the address bar.
export function parseAuthCallback(location) {
  const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
  const query = new URLSearchParams(location.search);
  return {
    code: query.get('code'),
    error: ['error', 'error_code', 'error_description'].some((name) => query.has(name) || hash.has(name)),
    hasCredentials: query.has('code') || hash.has('access_token') || hash.has('refresh_token'),
  };
}

export function cleanAuthUrl(location, history) {
  const query = new URLSearchParams(location.search);
  for (const name of ['error', 'error_code', 'error_description', 'code']) query.delete(name);
  const search = query.toString();
  history.replaceState(history.state, '', location.pathname + (search ? `?${search}` : ''));
}
