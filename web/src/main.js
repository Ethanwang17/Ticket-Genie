import './styles.css';
import { createApp } from './app.js';
import { ConfigError, readConfig } from './config.js';

const root = document.getElementById('app');

async function createClientFor(config) {
  // The env check is replaced at build time, so live builds drop the mock chunk.
  if (import.meta.env.VITE_USE_MOCK === 'true') {
    const { createMockClient } = await import('./mock-client.js');
    const scenario = new URLSearchParams(window.location.search).get('scenario') || 'default';
    return createMockClient({ scenario, storage: window.sessionStorage, location: window.location });
  }
  const { createClient } = await import('@supabase/supabase-js');
  return createClient(config.url, config.key, {
    auth: { flowType: 'pkce', detectSessionInUrl: false, persistSession: true, autoRefreshToken: true },
  });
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
  const client = await createClientFor(config);
  await createApp({ root, client, config }).start();
}

boot().catch((error) => {
  console.error('Ticket Genie initialization failed', error?.name);
  root.replaceChildren(Object.assign(document.createElement('p'), {
    className: 'card notice error',
    textContent: "Ticket Genie couldn't start. Reload the page to try again.",
  }));
});
