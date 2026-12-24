const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { createRequire } = require("node:module");
const { join, resolve } = require("node:path");

const fromFrontend = createRequire(resolve(__dirname, "../../../frontend/package.json"));
const { chromium } = fromFrontend("playwright-core");
const [, , origin, executablePath, dataPath, python, entry, evidence] = process.argv;
const seed = JSON.parse(readFileSync(dataPath, "utf8"));
const exportPath = "/api/internal/event-exports";
const auditPath = "/api/audit-events";
const errorsPath = "/api/system/errors";
const scopedPaths = [
  [`/projects/${seed.project}/timeline`, "项目时间线"],
  [`/jobs/${seed.job}/events`, "任务事件"],
];
const button = (page, name) => page.getByRole("button", { name, exact: true });
const field = (page, name) => page.getByLabel(name, { exact: true });
const heading = (page, name) => page.getByRole("heading", { name, exact: true });
const records = (page) => page.locator(".event-record");
const alert = (page, text) => page.getByRole("alert").filter({ hasText: text });
const open = (page, hash) => page.goto(origin + entry + "#" + hash);

async function observe(page, method, path, act, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse((r) => new URL(r.url()).pathname === path && r.request().method() === method),
    act(),
  ]);
  assert.equal(response.status(), status, method + " " + path);
  const payload = await response.json();
  assert.match(await response.headerValue("x-request-id"), /^[a-f0-9-]{36}$/);
  assert.equal(await response.headerValue("cache-control"), "private, no-store");
  return { response, payload };
}

async function auth(context, username, password) {
  const headers = { Origin: origin };
  const { csrf_token } = await (await context.request.get(origin + "/api/setup", { headers })).json();
  const response = await context.request.post(origin + "/api/auth/login", {
    headers: { ...headers, "X-JD-Session": csrf_token }, data: { username, password },
  });
  assert.equal(response.ok(), true);
  const session = await response.json();
  return { ...headers, "X-JD-Session": session.csrf_token };
}

function toLocal(timestamp) {
  const date = new Date(timestamp);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

async function ownerChecks(owner) {
  await heading(owner, "操作审计").waitFor();
  await owner.getByText("第 1 页 · 25 条记录").waitFor();
  await field(owner, "请求编号").fill(seed.incident);
  await field(owner, "项目编号").fill(seed.project);
  await field(owner, "对象类型").selectOption("job");
  await field(owner, "对象编号").fill(seed.job);
  await field(owner, "错误码").fill("provider_timeout");
  const before = Date.parse(seed.occurredBefore);
  await field(owner, "开始时间").fill(toLocal(before - 3_600_000));
  await field(owner, "结束时间（不含）").fill(toLocal(before + 3_600_000));

  const { response: first, payload: firstPage } = await observe(owner, "GET", auditPath, () => button(owner, "查询").click());
  const filters = Object.fromEntries(new URL(first.url()).searchParams);
  assert.deepEqual(Object.keys(filters).sort(),
    ["error_code", "from_time", "limit", "object_id", "object_type", "project_id", "request_id", "until_time"].sort());
  assert.equal(firstPage.items.length, 25);
  assert(firstPage.items.every((item) => item.request_id === seed.incident && item.object_id === seed.job));
  const second = await observe(owner, "GET", auditPath, () => button(owner, "下一页").click());
  assert.equal(new URL(second.response.url()).searchParams.get("before_id"), String(firstPage.next_before_id));
  await owner.getByText("第 2 页 · 2 条记录").waitFor();
  assert.equal(await records(owner).count(), 2);
  assert.equal(await button(owner, "下一页").isDisabled(), true);
  const previous = await observe(owner, "GET", auditPath, () => button(owner, "上一页").click());
  assert.deepEqual(previous.payload, firstPage);
  await observe(owner, "GET", auditPath, () => button(owner, "下一页").click());
  await owner.getByText("第 2 页 · 2 条记录").waitFor();

  execFileSync(python, ["-X", "utf8", "-B", "-m", "scripts.testing.events_browser_acceptance", "--age-session"]);
  const refused = await observe(owner, "POST", exportPath, () => button(owner, "导出本页 JSON").click(), 403);
  assert.equal(refused.payload.code, "reauthentication_required");
  assert.equal(await refused.response.headerValue("content-disposition"), null);
  await alert(owner, refused.payload.request_id).waitFor();
  await field(owner, "当前密码").fill("incorrect-fixture-password");
  const invalid = await Promise.all([
    owner.waitForResponse((r) => new URL(r.url()).pathname === "/api/auth/reauthenticate"),
    button(owner, "验证并导出").click(),
  ]);
  assert.equal(invalid[0].status(), 401);
  await alert(owner, (await invalid[0].json()).request_id).waitFor();
  assert.equal(await field(owner, "当前密码").inputValue(), "");
  await field(owner, "当前密码").fill(seed.ownerPassword);
  const [download, issued] = await Promise.all([
    owner.waitForEvent("download"),
    observe(owner, "POST", exportPath, () => button(owner, "验证并导出").click()),
  ]);
  const body = issued.response.request().postDataJSON();
  assert.deepEqual(body, { ...filters, limit: 25, kind: "audit", before_id: firstPage.next_before_id });
  assert.match(await issued.response.request().headerValue("x-jd-session"), /^[a-f0-9]{64}$/);
  assert.equal(await issued.response.request().headerValue("origin"), origin);
  assert.match(await issued.response.headerValue("content-disposition"), /attachment; filename="events.json"/);
  assert.equal(download.suggestedFilename(), "events.json");
  const attachment = readFileSync(await download.path(), "utf8");
  assert.deepEqual(JSON.parse(attachment), issued.payload);
  assert.deepEqual(issued.payload.items, second.payload.items);
  assert(!attachment.includes(seed.ownerPassword) && !attachment.includes(seed.operatorPassword));
  await owner.getByText("下载已发起。请求编号 " + issued.payload.request_id).waitFor();

  const { payload: audit } = await observe(owner, "GET", auditPath, async () => {
    await field(owner, "请求编号").fill(issued.payload.request_id);
    await field(owner, "项目编号").clear();
    await field(owner, "对象类型").selectOption("");
    await field(owner, "对象编号").clear();
    await field(owner, "错误码").clear();
    await button(owner, "查询").click();
  });
  assert.equal(audit.items[0].action, "export_download_issued");
  assert.equal(audit.items[0].object_id, issued.payload.export_id);
  await observe(owner, "GET", auditPath, async () => {
    await field(owner, "请求编号").fill(seed.incident);
    await button(owner, "查询").click();
  });
  await observe(owner, "GET", errorsPath,
    () => owner.getByRole("navigation", { name: "店铺日志" }).getByRole("link", { name: "系统错误" }).click());
  await owner.getByText("worker_unavailable", { exact: true }).waitFor();
  assert.equal(await field(owner, "请求编号").inputValue(), seed.incident);
  if (evidence) await owner.screenshot({ path: join(evidence, "owner-system-errors.png"), fullPage: true });
  let releaseQuery;
  const pendingQuery = new Promise((resolve) => { releaseQuery = resolve; });
  await owner.route("**/api/system/errors?*", async (route) => {
    await pendingQuery;
    await route.abort();
  }, { times: 1 });
  try {
    await button(owner, "清空筛选").click();
    await owner.getByText("正在读取事件…").waitFor();
    assert.equal(await records(owner).count(), 0);
  } finally {
    releaseQuery();
  }
  await alert(owner, "请求失败").waitFor();
  assert.equal(await records(owner).count(), 0);
  const retry = await observe(owner, "GET", errorsPath, () => button(owner, "重试查询").click());
  assert.equal(new URL(retry.response.url()).searchParams.has("request_id"), false);
  await observe(owner, "GET", errorsPath, async () => {
    await field(owner, "请求编号").fill(randomUUID());
    await button(owner, "查询").click();
  });
  await owner.getByText("没有符合条件的事件。").waitFor();
  assert.equal(await button(owner, "导出本页 JSON").isDisabled(), true);
  await observe(owner, "GET", errorsPath, async () => {
    await field(owner, "请求编号").fill("invalid");
    await button(owner, "查询").click();
  }, 422);
  await alert(owner, "事件查询参数无效").waitFor();
  await observe(owner, "GET", errorsPath, () => button(owner, "清空筛选").click());
  const correlated = await observe(owner, "GET", `/api/jobs/${seed.job}/events`,
    () => owner.getByRole("link", { name: seed.job, exact: true }).click());
  assert.equal(new URL(correlated.response.url()).searchParams.get("request_id"), seed.incident);
  await heading(owner, "任务事件").waitFor();
  await owner.getByText(seed.charge, { exact: true }).waitFor();
  const [, jobExport] = await Promise.all([
    owner.waitForEvent("download"),
    observe(owner, "POST", exportPath, () => button(owner, "导出本页 JSON").click()),
  ]);
  assert.deepEqual(jobExport.response.request().postDataJSON(), {
    kind: "job", request_id: seed.incident, limit: 25, object_type: "job", object_id: seed.job,
  });
  assert.equal(jobExport.payload.items.length, 2);
}

async function operationLinks(owner) {
  for (const { action, job, request, original } of seed.operations) {
    const audit = await observe(owner, "GET", auditPath, () => open(owner, `/events/audit?request_id=${request}`));
    assert.deepEqual(audit.payload.items.map((item) => [item.action, item.object_id]), [[action, job]]);
    const history = await observe(owner, "GET", `/api/jobs/${job}/events`,
      () => owner.getByRole("link", { name: job, exact: true }).click());
    assert.equal(new URL(history.response.url()).searchParams.has("request_id"), false);
    assert.deepEqual(history.payload.items.map((item) => [item.action, item.request_id]), [
      [action === "job_cancelled" ? "status_changed" : "recovered", original], ["created", original],
    ]);
    await heading(owner, "任务事件").waitFor();
    assert.equal(await field(owner, "请求编号").inputValue(), "");
    await heading(owner, "创建任务").waitFor();
    if (evidence) await owner.screenshot({ path: join(evidence, `${action}-history.png`), fullPage: true });
    console.log(`${action} opened original lifecycle ${original} for job ${job}`);
  }
}

async function operatorChecks(operator, owner, ownerHeaders) {
  for (const [path, title] of scopedPaths) {
    await observe(operator, "GET", "/api" + path, () => open(operator, path + "?request_id=" + seed.incident));
    await heading(operator, title).waitFor();
    await records(operator).first().waitFor();
    assert.equal(await button(operator, "导出本页 JSON").count(), 0);
    assert.equal(await operator.getByText(seed.charge, { exact: true }).count(), 0);
  }
  await operator.getByText("待核对", { exact: true }).waitFor();
  if (evidence) await operator.screenshot({ path: join(evidence, "operator-job-events.png"), fullPage: true });
  assert(await operator.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), "mobile overflow");
  await observe(operator, "GET", `/api/projects/${seed.unrelated}/timeline`,
    () => open(operator, `/projects/${seed.unrelated}/timeline`), 403);
  await alert(operator, "当前账号无权访问该记录").waitFor();
  await open(operator, "/events/system-errors");
  await alert(operator, "仅负责人可查看系统错误").waitFor();
  assert.equal(await operator.getByRole("navigation", { name: "店铺日志" }).count(), 0);
  const removed = await owner.request.delete(origin + `/api/projects/${seed.project}/members/${seed.operator}`,
    { headers: ownerHeaders });
  assert.equal(removed.ok(), true);
  for (const [path] of scopedPaths) {
    const denied = await observe(operator, "GET", "/api" + path, () => open(operator, path), 403);
    await alert(operator, denied.payload.request_id).waitFor();
    assert.equal(await records(operator).count(), 0);
  }
}

async function main() {
  const browser = await chromium.launch({ executablePath, headless: true });
  try {
    const ownerContext = await browser.newContext({ ignoreHTTPSErrors: true });
    const operatorContext = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 375, height: 800 } });
    ownerContext.setDefaultTimeout(10_000);
    operatorContext.setDefaultTimeout(10_000);
    const ownerHeaders = await auth(ownerContext, "owner", seed.ownerPassword);
    await auth(operatorContext, "operator", seed.operatorPassword);
    const owner = await ownerContext.newPage();
    const operator = await operatorContext.newPage();
    await open(owner, "/events/audit");
    await ownerChecks(owner);
    await operationLinks(owner);
    await operatorChecks(operator, owner, ownerHeaders);
    for (const page of [owner, operator]) {
      assert.deepEqual(await page.evaluate(() => [localStorage.length, sessionStorage.length]), [0, 0]);
    }
    console.log("Edge passed event filters, cursor pages, safe failures, request correlation, scoped access, and reauthenticated private export.");
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
