import { defineConfig } from 'vite';

export default defineConfig({
  base: './',
  build: { sourcemap: false },
  test: { environment: 'jsdom' },
});
