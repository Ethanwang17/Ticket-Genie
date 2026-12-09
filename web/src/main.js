import './styles.css';
import { createApp } from './app.js';
import { ConfigError, readConfig } from './config.js';

const root = document.getElementById('app');

async function createClientFor(config) {
  // The env check is replaced at build time, so live builds drop the mock chunk.
  if (import.meta.env.VITE_USE_MOCK === 'true') {
    const { createMockClient, renderMockLinks } = await import('./mock-client.js');
    const scenario = new URLSearchParams(window.location.search).get('scenario') || 'default';
    // Real magic links open as a fresh page load; mimic that for hash links.
    window.addEventListener('hashchange', () => window.location.reload());
    const client = createMockClient({ scenario, storage: window.sessionStorage, location: window.location });
    return { client, sentExtras: renderMockLinks };
  }
  const { createClient } = await import('@supabase/supabase-js');
  const client = createClient(config.url, config.key, {
    auth: { flowType: 'implicit', detectSessionInUrl: true, persistSession: true, autoRefreshToken: true },
  });
  return { client, sentExtras: null };
}

async function boot() {
  let config;
  try {
    config = readConfig(import.meta.env.VITE_USE_MOCK === 'true' ? { VITE_USE_MOCK: 'true' } : {
      VITE_SUPABASE_URL: import.meta.env.VITE_SUPABASE_URL,
      VITE_SUPABASE_PUBLISHABLE_KEY: import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY,
      VITE_AUTH_REDIRECT_URL: import.meta.env.VITE_AUTH_REDIRECT_URL,
    }, window.location);
  } catch (error) {
    if (!(error instanceof ConfigError)) throw error;
    console.error(error.message);
    root.replaceChildren(Object.assign(document.createElement('p'), {
      className: 'card notice error',
      textContent: 'This site is not configured yet.',
    }));
    return;
  }
  const { client, sentExtras } = await createClientFor(config);
  await createApp({ root, client, config, sentExtras }).start();
}

boot().catch((error) => {
  console.error(error);
  root.replaceChildren(Object.assign(document.createElement('p'), {
    className: 'card notice error',
    textContent: "Ticket Genie couldn't start. Reload the page to try again.",
  }));
});
