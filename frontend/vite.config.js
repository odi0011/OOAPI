import { fileURLToPath, URL } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { createBuildManifestPlugin } from './build-manifest.mjs';

const frontendRoot = fileURLToPath(new URL('.', import.meta.url));

export default defineConfig({
  plugins: [react(), tailwindcss(), createBuildManifestPlugin(frontendRoot)],
  base: '/static/app/',
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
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
