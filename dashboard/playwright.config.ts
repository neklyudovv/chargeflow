import { defineConfig } from '@playwright/test';

const externalServer = Boolean(process.env.DASHBOARD_URL);

export default defineConfig({
  testDir: './e2e',
  use: {
    baseURL: process.env.DASHBOARD_URL ?? 'http://127.0.0.1:5173',
    trace: 'retain-on-failure',
  },
  webServer: externalServer
    ? undefined
    : {
        command: 'npm run dev',
        url: 'http://127.0.0.1:5173',
        reuseExistingServer: true,
      },
});
