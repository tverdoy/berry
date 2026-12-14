import path from 'node:path';
import { fileURLToPath } from 'node:url';

import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

import { resolveViteServerOptions } from './e2e/worktree-env-pure.ts';
import { loadDotenvSafeKeys } from './e2e/worktree-env.ts';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

export default defineConfig(() => {
  // Читаем строго белый список несекретных параметров из корневого/worktree .env
  // без вызова loadEnv(..., 'BERRY_'), чтобы секреты (BERRY_MASTER_KEY, BERRY_DATABASE_URL)
  // никогда не попадали ни в браузерный бандл (import.meta.env), ни в debug-логи `vite:env`.
  const dotenvValues = loadDotenvSafeKeys(repoRoot);
  const { frontendPort, previewPort, apiTarget } = resolveViteServerOptions(
    dotenvValues,
    process.env,
  );

  return {
    plugins: [react()],
    server: {
      port: frontendPort,
      strictPort: true,
      proxy: {
        '/api': { target: apiTarget, changeOrigin: true },
        '/health': { target: apiTarget, changeOrigin: true },
      },
    },
    preview: { port: previewPort, strictPort: true },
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
  };
});
