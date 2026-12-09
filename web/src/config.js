// Reads build-time settings. The browser may only ever hold a publishable key.

export const PRODUCTION_URL = 'https://ticketgenie.ethanw.dev/';

export class ConfigError extends Error {}

export function readConfig(env, location) {
  if (env.VITE_USE_MOCK === 'true') {
    return { mode: 'mock', redirectUrl: defaultRedirect(location) };
  }
  const url = (env.VITE_SUPABASE_URL || '').trim();
  const key = (env.VITE_SUPABASE_PUBLISHABLE_KEY || '').trim();
  if (!url || !key) {
    throw new ConfigError('VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY must be set at build time.');
  }
  if (!/^https?:\/\//.test(url)) {
    throw new ConfigError('VITE_SUPABASE_URL must be an http(s) URL.');
  }
  if (!key.startsWith('sb_publishable_')) {
    // Secret keys and legacy service_role JWTs must never ship to a browser.
    throw new ConfigError('VITE_SUPABASE_PUBLISHABLE_KEY must be a Supabase publishable key (sb_publishable_...).');
  }
  const redirectUrl = (env.VITE_AUTH_REDIRECT_URL || '').trim() || PRODUCTION_URL;
  let callback;
  try {
    callback = new URL(redirectUrl);
  } catch {
    throw new ConfigError('VITE_AUTH_REDIRECT_URL must be an absolute URL.');
  }
  const loopback = callback.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(callback.hostname);
  if ((!loopback && callback.protocol !== 'https:') || callback.username || callback.password ||
      callback.search || callback.hash || (location.origin && callback.origin !== location.origin)) {
    throw new ConfigError('The Auth redirect must be a same-origin HTTPS URL or a local development URL.');
  }
  return { mode: 'live', url, key, redirectUrl: callback.href };
}

function defaultRedirect(location) {
  return location.origin + location.pathname;
}
