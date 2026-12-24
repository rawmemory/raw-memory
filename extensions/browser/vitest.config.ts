import { defineConfig } from 'vitest/config';

export default defineConfig({
  define: { __READER_STORE__: 'false' },
  test: {
    environment: 'jsdom',
    globals: true,
  },
});
