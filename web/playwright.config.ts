import { defineConfig } from '@playwright/test'

// 真实浏览器验收：默认跑部署好的现场栈（web 8090）。
// 可通过 E2E_BASE_URL / E2E_CHROME_PATH / E2E_CHANNEL 覆盖。
// 例：E2E_CHROME_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" pnpm e2e
export default defineConfig({
  testDir: './tests',
  testMatch: [
    '**/editor-basemap.spec.ts',
    '**/bidirectional.spec.ts',
    '**/lane-render.spec.ts',
    '**/path-roundtrip.spec.ts',
    '**/map-template.spec.ts',
    '**/ops-tabs.spec.ts',
    '**/e2e.spec.ts',
    '**/reliability.spec.ts',
  ],
  timeout: 90_000,
  expect: { timeout: 15_000 },
  retries: 0,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? 'http://127.0.0.1:8090',
    headless: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    ...(process.env.E2E_CHANNEL ? { channel: process.env.E2E_CHANNEL } : {}),
    ...(process.env.E2E_CHROME_PATH
      ? { launchOptions: { executablePath: process.env.E2E_CHROME_PATH } }
      : {}),
  },
})
