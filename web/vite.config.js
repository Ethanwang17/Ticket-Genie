import { defineConfig, loadEnv } from 'vite';
import { readConfig } from './src/config.js';

export default defineConfig(({ command, mode }) => {
  if (command === 'build') {
    const env = loadEnv(mode, process.cwd(), 'VITE_');
    if (mode === 'mock' || env.VITE_USE_MOCK === 'true') {
      throw new Error('Mock mode is for local development only.');
    }
    readConfig(env, { origin: '', pathname: '/' });
  }
  return { base: './', build: { sourcemap: false }, test: { environment: 'jsdom' } };
});
