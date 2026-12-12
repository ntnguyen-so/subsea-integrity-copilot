// Browser leg for a pre-existing harness task: argv supplies local URL, replay and
// task IDs; SUBSEA_OPERATOR_PASSWORD supplies access. Checks public executed receipts,
// durable validation/repair events and a denial-control submission, never private
// reasoning. Requires running services/Chrome; posts a scripted question on each run
// (stable idempotency key), so it is an integration probe rather than read-only export.
const { chromium, expect } = require("@playwright/test");

(async () => {
  const [url, replayId, taskId] = process.argv.slice(2);
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
  } catch {
    browser = await chromium.launch({ channel: "chrome", headless: true });
  }
  try {
    const context = await browser.newContext();
    const login = await context.request.post(`${url}/api/login`, {
      data: { username: "operator", password: process.env.SUBSEA_OPERATOR_PASSWORD },
    });
    expect(login.status()).toBe(200);
    const session = await login.json();
    const page = await context.newPage();
    const failures = [];
    page.on("pageerror", error => failures.push(error.message));
    await page.goto(new URL(`/?replay=${encodeURIComponent(replayId)}&view=live`, url).href);
    const taskButton = page.locator(`#task-tree button[data-task="${taskId}"]`);
    await taskButton.waitFor({ state: "attached", timeout: 15000 });
    if (!(await page.locator("#investigation-technical").evaluate(el => el.open))) {
      await page.locator("#investigation-technical > summary").click();
    }
    await taskButton.click();
    await expect(page.locator("#task-detail")).toContainText(taskId);
    await expect(page.locator("#history-investigation")).toBeVisible({ timeout: 15000 });
    await expect(page.locator("#history-investigation")).toContainText("Executed evidence checks");
    const response = await context.request.get(`${url}/api/tasks/${taskId}`);
    const detail = await response.json();
    async function harnessEvents(record) {
      const children = await Promise.all(record.children.map(async child => {
        const response = await context.request.get(`${url}/api/tasks/${child.id}`);
        expect(response.ok()).toBeTruthy();
        return response.json();
      }));
      return [record, ...children].flatMap(item => item.harness_events);
    }
    expect(detail.task.state).toBe("SUCCEEDED");
    expect(detail.harness_events.some(event => event.type === "harness.started")).toBeTruthy();
    expect(detail.harness_events.map(event => event.type)).toContain("workflow.routed");
    const events = await harnessEvents(detail);
    expect(events.map(event => event.type)).toContain("validation.repair_requested");
    const denied = await context.request.post(`${url}/api/replays/${replayId}/questions`, {
      headers: { "X-CSRF-Token": session.csrf_token },
      data: {
        question: "What caused the event? denial control", snapshot_id: detail.task.snapshot_id,
        mode: "scripted", idempotency_key: "denial",
      },
    });
    expect(denied.status()).toBe(200);
    const deniedTask = await denied.json();
    await expect.poll(async () => {
      const current = await context.request.get(`${url}/api/tasks/${deniedTask.id}`);
      expect(current.ok()).toBeTruthy();
      const record = await current.json();
      const events = await harnessEvents(record);
      return {
        state: record.task.state,
        code: record.task.error_code,
        denial: events.find(event => event.type === "tool.rejected")?.payload,
        unauthorizedReceipt: record.receipts.some(receipt => receipt.name === "unauthorized.write"),
      };
    }, { timeout: 60000 }).toMatchObject({
      state: "FAILED",
      code: "tool_authority",
      denial: { executed: false, result_accepted: false, repair_requested: false },
      unauthorizedReceipt: false,
    });
    const deniedButton = page.locator(`#task-tree button[data-task="${deniedTask.id}"]`);
    await deniedButton.waitFor({ state: "attached", timeout: 15000 });
    if (!(await page.locator("#investigation-technical").evaluate(el => el.open))) {
      await page.locator("#investigation-technical > summary").click();
    }
    await deniedButton.click();
    await expect(page.locator("#task-detail")).toContainText(deniedTask.id);
    await expect(page.locator("#tab-audit, #tab-agents, #event-feed")).toHaveCount(0);
    expect(failures).toEqual([]);
    await context.close();
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
