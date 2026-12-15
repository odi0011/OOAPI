import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: '/static/app/',
  build: {
    outDir: '../static/app',
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('/node_modules/')) return;
          if (/\/node_modules\/(react|react-dom|scheduler)\//.test(id)) return 'react-vendor';
          // Only group components used on the dashboard. Keep panel-specific dependencies lazy.
          if (/\/antd\/es\/(button|input|select|tooltip|typography)\//.test(id)) return 'antd-controls';
        },
      },
    },
  },
});
