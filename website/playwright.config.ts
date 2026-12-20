import {defineConfig, devices} from '@playwright/test';

const baseURL = `http://127.0.0.1:${process.env.SITE_SMOKE_PORT ?? 4173}/OptPilot/`;

export default defineConfig({
  testDir: './tests',
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  reporter: [['list'], ['html', {open: 'never'}]],
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    {name: 'desktop', use: {...devices['Desktop Chrome']}},
    {name: 'mobile', use: {...devices['Pixel 7']}},
  ],
  webServer: {
    command: 'node scripts/serve-smoke.mjs',
    url: baseURL,
    reuseExistingServer: false,
  },
});
