import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const apiTarget = process.env.BERRY_API_URL ?? 'http://localhost:8000';
// Порт фронтенда: раннер полного сценария уводит его со стандартного 5173,
// когда порт занят другим стеком.
const frontendPort = Number(process.env.BERRY_E2E_FRONTEND_PORT ?? 5173);

export default defineConfig({
  plugins: [react()],
  server: {
    port: frontendPort,
    strictPort: true,
    proxy: {
      '/api': { target: apiTarget, changeOrigin: true },
      '/health': { target: apiTarget, changeOrigin: true },
    },
  },
  preview: { port: 4173, strictPort: true },
  build: {
    outDir: 'dist',
    sourcemap: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/liquid-gl')) {
            return 'liquid-gl';
          }
          return undefined;
        },
      },
    },
  },
});
