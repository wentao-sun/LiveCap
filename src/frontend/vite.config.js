import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

// 开发期 /api 与 WebSocket 均代理到 FastAPI 后端
export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8765',
        ws: true,
        changeOrigin: true,
      },
    },
  },
})
