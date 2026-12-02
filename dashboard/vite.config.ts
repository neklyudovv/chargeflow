import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    proxy: {
      '/api/v1': {
        target: process.env.VITE_BACKEND_PROXY ?? 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/analytics/v1': {
        target: process.env.VITE_ANALYTICS_PROXY ?? 'http://127.0.0.1:8100',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/analytics\/v1/, '/v1'),
      },
    },
  },
});
