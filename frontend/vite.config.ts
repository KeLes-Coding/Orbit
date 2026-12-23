import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { resolve } from 'path'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const allowedHosts = env.ORBIT_FRONTEND_ALLOWED_HOSTS?.split(',')
    .map((host) => host.trim())
    .filter(Boolean)

  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        '@': resolve(__dirname, 'src'),
      },
    },
    server: {
      strictPort: env.ORBIT_DEV_STRICT_PORT === 'true',
      allowedHosts: allowedHosts?.length ? allowedHosts : undefined,
      proxy: {
        '/api': {
          target: `http://127.0.0.1:${env.ORBIT_BACKEND_PORT || '8000'}`,
          changeOrigin: true,
        },
      },
    },
  }
})
