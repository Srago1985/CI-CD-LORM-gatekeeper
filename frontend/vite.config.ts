import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import path from 'path'

// https://vite.dev/config/
// Backend for `npm run dev`; override with GK_API_URL if uvicorn runs elsewhere.
const apiTarget = process.env.GK_API_URL ?? 'http://127.0.0.1:8000'

// API paths share prefixes with SPA routes: `/audit` is API, `/audit/view` is a page.
// Everything under these prefixes except `.../view` goes to the backend.
const apiPaths = '^/(session|ui-context|analyses|recommendations|capabilities|audit|executions|sandbox|agent|demo)(?!.*/view(\\?|$))'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      [apiPaths]: {
        target: apiTarget,
        changeOrigin: true,
        // The backend rejects requests whose Origin differs from its own address.
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq) => {
            if (proxyReq.getHeader('origin')) proxyReq.setHeader('origin', apiTarget)
          })
        },
      },
    },
  },
  build: {
    outDir: path.resolve(import.meta.dirname, '../src/gatekeeper/static'),
    emptyOutDir: true,
  },
})
