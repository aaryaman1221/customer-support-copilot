import { defineConfig } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { resolve } from "node:path";

const root = resolve(__dirname, "..");
const baseURL = "http://127.0.0.1:3100";
const apiURL = "http://127.0.0.1:8100";
const simulatorURL = "http://127.0.0.1:8200";
process.env.COPILOT_E2E_ZENDESK_SECRET ??= randomUUID();
process.env.COPILOT_E2E_ZENDESK_TOKEN ??= randomUUID();
const zendesk = {
  ZENDESK_ACCOUNT_ID: "10001",
  ZENDESK_WEBHOOK_ID: "playwright-hook",
  ZENDESK_WEBHOOK_SECRET: process.env.COPILOT_E2E_ZENDESK_SECRET,
  ZENDESK_READ_TOKEN: process.env.COPILOT_E2E_ZENDESK_TOKEN,
};

export default defineConfig({
  testDir: "./tests",
  workers: 1,
  timeout: 60_000,
  use: {
    baseURL,
    channel: process.env.COPILOT_CHROME_CHANNEL,
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  webServer: [
    {
      cwd: root,
      command: ".venv/bin/python -m uvicorn support_copilot.review_api:create_app --factory --port 8100",
      url: `${apiURL}/tickets`,
      env: zendesk,
      timeout: 30_000,
    },
    {
      cwd: root,
      command: ".venv/bin/python -m uvicorn support_copilot.zendesk_simulator:create_app --factory --port 8200",
      url: `${simulatorURL}/health`,
      env: { ...zendesk, ZENDESK_SIM_FAIL_FIRST: "1",
        ZENDESK_SIM_FIXTURE: resolve(root, ".cache/zendesk-e2e.json") },
      timeout: 30_000,
    },
    {
      cwd: __dirname,
      command: "npm run dev -- --port 3100",
      url: baseURL,
      env: { COPILOT_API_URL: apiURL, NEXT_TELEMETRY_DISABLED: "1" },
      timeout: 60_000,
    },
  ],
});
