import { fileURLToPath, URL } from 'node:url';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const webPort = Number.parseInt(process.env.VITE_AGENTHUB_WEB_PORT || '43073', 10);
const apiProxyUrl = process.env.VITE_AGENTHUB_API_PROXY_URL || 'http://127.0.0.1:43080';

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@agenthub/protocol': fileURLToPath(new URL('../../packages/protocol/ts/src/index.ts', import.meta.url)),
    },
  },
  build: {
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          const normalized = id.replace(/\\/g, '/');
          if (!normalized.includes('/node_modules/')) return undefined;
          if (normalized.includes('/node_modules/@xyflow/') || normalized.includes('/node_modules/d3-')) {
            return 'vendor-xyflow';
          }
          if (normalized.includes('/node_modules/byted-ailab-speech-sdk/')) {
            return 'vendor-voice-sdk';
          }
          if (
            normalized.includes('/node_modules/react-dom/')
            || normalized.includes('/node_modules/react/')
            || normalized.includes('/node_modules/scheduler/')
          ) {
            return 'vendor-react';
          }
          if (normalized.includes('/node_modules/marked/') || normalized.includes('/node_modules/dompurify/')) {
            return 'vendor-markdown';
          }
          if (normalized.includes('/node_modules/lucide-react/')) {
            return 'vendor-icons';
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: webPort,
    proxy: {
      '/api': apiProxyUrl,
      '/healthz': apiProxyUrl,
    },
  },
  test: {
    environment: 'happy-dom',
    setupFiles: ['./src/test/setup.ts'],
    testTimeout: 15000,
    maxWorkers: 4,
  },
});

