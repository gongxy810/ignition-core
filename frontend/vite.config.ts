import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 后端地址：默认 127.0.0.1:8765；联调 / 测试可用 IGNITION_BACKEND=127.0.0.1:18765 指向临时实例
const backend = process.env.IGNITION_BACKEND ?? '127.0.0.1:8765'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: `http://${backend}`,
        changeOrigin: true,
      },
      '/ws': {
        target: `ws://${backend}`,
        ws: true,
      },
    },
  },
})
