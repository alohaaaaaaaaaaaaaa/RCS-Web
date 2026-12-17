import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'
import pkg from './package.json'

// 开发代理：前端只访问 BFF 的 /api（保留前缀，BFF 内部自己剥离）。
// 浏览器不直连 kernel；内核读写都经 BFF（Docker/native/生产同一条路径）。
export default defineConfig({
  plugins: [vue()],
  define: { __APP_VERSION__: JSON.stringify(pkg.version) },
  server: {
    port: 5173,
    host: true, // 同时监听 IPv4/IPv6（避免 127.0.0.1:5173 被拒、localhost 才能通的问题）
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
