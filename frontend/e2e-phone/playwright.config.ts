import { defineConfig, devices } from "@playwright/test";

/**
 * Listening on a phone, in the browser engines phones use, with their autoplay rules left on.
 *
 *     npm run build && npm run e2e:phone
 *
 * Unlike `e2e/`, this needs no server: `server.mjs` serves the build and a stand-in API.
 * Playwright's WebKit is Safari's engine but not an iPhone: a locked screen, the silent
 * switch and the limits iOS alone adds still need a real one.
 */
const PORT = Number(process.env.PHONE_PORT ?? 5175);

export default defineConfig({
  testDir: ".",
  timeout: 60_000,
  expect: { timeout: 15_000 },
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["list"]] : [["list"]],
  outputDir: "../e2e/.results",
  use: { baseURL: `http://127.0.0.1:${PORT}`, trace: "retain-on-failure" },
  projects: [
    { name: "iphone", use: { ...devices["iPhone 15"] } },
    { name: "android", use: { ...devices["Pixel 7"] } },
  ],
  webServer: {
    command: "node server.mjs",
    url: `http://127.0.0.1:${PORT}/requests`,
    env: { PHONE_PORT: String(PORT) },
    reuseExistingServer: !process.env.CI,
  },
});
