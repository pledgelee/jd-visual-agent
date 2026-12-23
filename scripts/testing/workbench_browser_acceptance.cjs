const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { createRequire } = require("node:module");
const { join, resolve } = require("node:path");

const frontendRequire = createRequire(resolve(__dirname, "../../frontend/package.json"));
const { chromium } = frontendRequire("playwright-core");
const [, , origin, executablePath, reference, python, evidence] = process.argv;
const ownerPassword = "Workbench-Fixture-Owner-1";
const operatorPassword = "Workbench-Fixture-Operator-1";
const button = (page, name) => page.getByRole("button", { name, exact: true });
const field = (page, name) => page.getByLabel(name, { exact: true });

async function observe(page, method, path, action, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse(result => new URL(result.url()).pathname === path && result.request().method() === method),
    action(),
  ]);
  if (response.status() !== status) {
    const detail = await response.text().catch(() => "");
    assert.equal(response.status(), status, method + " " + path + " " + detail);
  }
  return response;
}

async function mutation(page, path, action, status = 201) {
  const response = await observe(page, "POST", path, action, status);
  assert.equal(await response.request().headerValue("origin"), origin);
  assert.match(await response.request().headerValue("x-jd-session"), /^[a-f0-9]{64}$/);
  return response;
}

async function direct(page, method, path, status, data, contentType = "application/json") {
  const token = (await (await page.request.get(origin + "/api/session")).json()).token;
  const response = await page.request.fetch(origin + path, {
    method, data, headers: { Origin: origin, "X-JD-Session": token, "Content-Type": contentType },
  });
  assert.equal(response.status(), status, method + " " + path + " " + await response.text());
  return response.json();
}

async function login(page, username, password, role) {
  await field(page, "登录名").fill(username);
  await field(page, "密码").fill(password);
  const response = await mutation(page, "/api/auth/login", () => button(page, "登录").click(), 200);
  assert.equal((await response.json()).user.role, role);
  await button(page, "退出").waitFor();
}

async function openWorkbench(page) {
  await page.goto(origin + "/generation");
  await field(page, "选择项目").waitFor();
  await page.locator('#provider option[value="qa-authorized"]').waitFor({ state: "attached" });
}

async function readProjectOptions(page) {
  return field(page, "选择项目").locator("option").allTextContents();
}

async function createProject(page, name) {
  await field(page, "新项目名称").fill(name);
  const response = await mutation(page, "/api/projects", () => button(page, "创建项目").click());
  const { project } = await response.json();
  await page.waitForFunction(id => document.querySelector("#project").value === id, project.id);
  return project.id;
}

async function grant(page, project, maxCalls, maxImages) {
  await page.getByText("批准当前生成设置", { exact: true }).click();
  await field(page, "调用上限").fill(String(maxCalls));
  await field(page, "图片上限").fill(String(maxImages));
  const future = new Date(Date.now() + 600_000);
  const localTime = new Date(future.getTime() - future.getTimezoneOffset() * 60_000);
  await field(page, "到期时间（本地时间）").fill(localTime.toISOString().slice(0, 16));
  const path = "/api/projects/" + project + "/authorizations";
  const response = await mutation(page, path, () => button(page, "创建授权").click());
  const { authorization } = await response.json();
  await page.waitForFunction(id => document.querySelector("#authorization").value === id, authorization.id);
  const sent = response.request().postDataJSON();
  assert.deepEqual([sent.max_calls, sent.max_images], [maxCalls, maxImages]);
  assert(Date.parse(sent.expires_at) > Date.now());
  return authorization;
}

async function assertBlocked(page, reason) {
  const submit = button(page, "提交生成任务");
  await page.locator("#submitHint").filter({ hasText: reason }).waitFor();
  assert(await submit.isDisabled());
  let submitted = false;
  const record = request => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/jobs") submitted = true;
  };
  page.on("request", record);
  try {
    await field(page, "画面要求").press("Enter");
    await submit.dispatchEvent("click");
    assert.equal(submitted, false);
  } finally {
    page.off("request", record);
  }
}

async function completed(page, id) {
  const card = page.locator(`[data-job-id="${id}"]`);
  await card.getByText("已完成", { exact: true }).waitFor({ timeout: 25_000 });
  return card.getByRole("link", { name: "下载原图" }).first();
}

async function checkDownload(page, download) {
  const response = await page.request.get(new URL(await download.getAttribute("href"), origin).href);
  assert.equal(response.status(), 200);
  assert.match(response.headers()["content-type"], /^image\/png/);
  assert.match(response.headers()["content-disposition"], /^attachment/);
}

async function capture(page, name) {
  if (evidence) await page.screenshot({ path: join(evidence, name + ".png"), fullPage: true });
}

async function scenario(browser) {
  const pageErrors = [];
  async function newAccountPage(viewport) {
    const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport });
    const page = await context.newPage();
    page.setDefaultTimeout(12_000);
    page.on("pageerror", error => pageErrors.push(error.message));
    await page.goto(origin + "/app");
    return page;
  }

  const owner = await newAccountPage({ width: 1280, height: 900 });
  await field(owner, "初始化码").fill(process.env.JD_SETUP_CODE);
  await field(owner, "店铺名称").fill("T-03 Fixture");
  await field(owner, "登录名").fill("owner");
  await field(owner, "显示名").fill("测试负责人");
  await field(owner, "新密码").fill(ownerPassword);
  await field(owner, "再次输入新密码").fill(ownerPassword);
  await mutation(owner, "/api/setup", () => button(owner, "创建店铺").click(), 200);
  await login(owner, "owner", ownerPassword, "owner");
  await field(owner, "登录名").fill("operator");
  await field(owner, "显示名").fill("测试运营");
  const invite = await mutation(owner, "/api/members", () => button(owner, "创建邀请").click(), 200);
  const member = (await invite.json()).member;

  const operator = await newAccountPage({ width: 375, height: 900 });
  await operator.getByRole("link", { name: "首次使用，接受邀请" }).click();
  await field(operator, "邀请码").fill(invite.request().postDataJSON().token);
  await field(operator, "新密码").fill(operatorPassword);
  await field(operator, "再次输入新密码").fill(operatorPassword);
  await mutation(operator, "/api/invitations/accept", () => button(operator, "激活账号").click(), 200);
  await login(operator, "operator", operatorPassword, "operator");

  await openWorkbench(owner);
  assert.deepEqual(await readProjectOptions(owner), ["请选择项目"]);
  const joined = await createProject(owner, "已加入项目");
  const other = await createProject(owner, "负责人专用项目");
  assert.deepEqual((await readProjectOptions(owner)).sort(), ["已加入项目", "负责人专用项目", "请选择项目"].sort());
  await openWorkbench(operator);
  await operator.getByText("当前账号尚未加入可访问项目。").waitFor();
  assert.deepEqual(await readProjectOptions(operator), ["请选择项目"]);
  assert.equal(await button(operator, "创建项目").count(), 0);
  await direct(owner, "POST", `/api/projects/${joined}/members`, 201, { user_id: member.id });
  await openWorkbench(operator);
  assert.deepEqual(await readProjectOptions(operator), ["请选择项目", "已加入项目"]);
  await field(operator, "选择项目").selectOption(joined);
  const emptyAuthorizations = await direct(operator, "GET", `/api/projects/${joined}/authorizations`, 200);
  assert.deepEqual(emptyAuthorizations.allowed_actions, ["authorization.read"]);
  assert.deepEqual(emptyAuthorizations.authorizations, []);

  await field(operator, "服务商").selectOption("qa-simulated");
  await field(operator, "生成方式").selectOption("edit");
  const uploaded = await mutation(operator, "/api/assets", () => field(operator, "参考图").setInputFiles(reference));
  assert.equal(new URL(uploaded.url()).searchParams.get("project_id"), joined);
  await operator.locator("#referenceLabel").filter({ hasText: "reference.png" }).waitFor();
  const referenceUrl = new URL(await operator.locator("#referenceImage").getAttribute("src"), origin);
  const referenceId = referenceUrl.pathname.split("/").at(-1);
  await field(operator, "画面要求").fill("运营编辑合成参考图");
  const blocked = await direct(operator, "POST", `/api/assets?project_id=${other}`, 403, Buffer.from("fixture"), "image/png");
  assert.match(blocked.detail, /不可见/);
  await direct(operator, "POST", "/api/jobs", 403, {
    project_id: other, provider_id: "qa-simulated", model: "qa-simulated-model", prompt: "越界请求",
    idempotency_key: randomUUID(),
  });

  // Commit the first request on the server but drop its response to exercise the browser's retry key.
  let first;
  const loseFirstResponse = async route => {
    if (route.request().method() !== "POST") return route.fallback();
    const response = await route.fetch();
    assert.equal(response.status(), 202);
    first = { request: route.request().postDataJSON(), body: await response.json() };
    await route.abort();
  };
  await operator.route(origin + "/api/jobs", loseFirstResponse);
  await button(operator, "提交生成任务").click();
  await operator.locator("#notice").filter({ hasText: "再次提交同一请求编号" }).waitFor();
  await operator.unroute(origin + "/api/jobs", loseFirstResponse);
  assert.equal(first.body.created, true);
  assert.equal(first.request.project_id, joined);
  assert.equal(first.request.reference_asset_id, referenceId);
  assert.equal(first.request.authorization_id, undefined);
  const retry = await mutation(operator, "/api/jobs", () => button(operator, "提交生成任务").click(), 202);
  const repeated = await retry.json();
  assert.equal(retry.request().postDataJSON().idempotency_key, first.request.idempotency_key);
  assert.equal(repeated.created, false);
  assert.equal(repeated.job.id, first.body.job.id);
  await operator.locator("#notice").filter({ hasText: "已返回原任务" }).waitFor();
  const operatorDownload = await completed(operator, repeated.job.id);
  assert.equal(operator.viewportSize().width, 375);
  console.log("Edge operator: joined project only, reason shown, scoped upload and edit, cross-project 403, retry returned the same job.");

  await field(owner, "选择项目").selectOption(joined);
  await field(owner, "画面要求").fill("负责人授权的合成生成");
  await assertBlocked(owner, "尚无服务调用授权");
  await direct(owner, "POST", "/api/jobs", 403, {
    project_id: joined, provider_id: "qa-authorized", model: "qa-authorized-model", prompt: "无授权",
    idempotency_key: randomUUID(),
  });
  await capture(owner, "no-authorization");
  const approved = await grant(owner, joined, 3, 4);
  const path = `/api/projects/${joined}/authorizations`;
  const listing = await direct(owner, "GET", path, 200);
  assert.deepEqual(listing.allowed_actions, ["authorization.read", "approval.budget"]);
  assert.equal(listing.authorizations[0].id, approved.id);
  const operatorListing = await direct(operator, "GET", path, 200);
  assert.deepEqual(operatorListing.allowed_actions, ["authorization.read"]);
  assert.deepEqual(operatorListing.authorizations.map(grant => grant.id), [approved.id]);
  await direct(operator, "POST", `${path}/${approved.id}/revoke`, 403);
  const summary = owner.locator("#authorizationSummary");
  await summary.getByText(approved.id, { exact: true }).waitFor();
  for (const label of ["模型", "尺寸", "质量", "调用上限", "图片上限", "到期时间"]) {
    await summary.getByText(label, { exact: true }).waitFor();
  }
  await field(owner, "尺寸").selectOption("1536x1024");
  await assertBlocked(owner, "超出所选授权");
  await field(owner, "尺寸").selectOption("1024x1024");

  await field(owner, "生成方式").selectOption("edit");
  await mutation(owner, "/api/assets", () => field(owner, "参考图").setInputFiles(reference));
  await owner.locator("#referencePreview").waitFor();
  await field(owner, "选择项目").selectOption(other);
  await owner.locator("#referencePreview").waitFor({ state: "hidden" });
  await field(owner, "选择项目").selectOption(joined);
  await field(owner, "选择授权").locator(`option[value="${approved.id}"]`).waitFor({ state: "attached" });
  assert.equal(await field(owner, "选择授权").inputValue(), "");
  assert.equal(await field(owner, "参考图").inputValue(), "");
  await field(owner, "生成方式").selectOption("generate");
  await field(owner, "选择授权").selectOption(approved.id);
  await capture(owner, "approved-scope");
  const submitted = await mutation(owner, "/api/jobs", () => button(owner, "提交生成任务").click(), 202);
  assert.equal(submitted.request().postDataJSON().authorization_id, approved.id);
  assert.equal(submitted.request().postDataJSON().project_id, joined);
  const ownerJob = (await submitted.json()).job;
  const ownerDownload = await completed(owner, ownerJob.id);
  await checkDownload(owner, ownerDownload);

  await owner.reload();
  await field(owner, "选择项目").locator(`option[value="${joined}"]`).waitFor({ state: "attached" });
  await field(owner, "选择项目").selectOption(joined);
  await field(owner, "选择授权").selectOption(approved.id);
  await field(owner, "画面要求").fill("撤回后尝试提交");
  await direct(owner, "POST", path + "/" + approved.id + "/revoke", 200);
  await assertBlocked(owner, "已撤回");
  await capture(owner, "revoked-authorization");
  const expiring = await grant(owner, joined, 2, 2);
  execFileSync(python, ["-B", "-m", "scripts.testing.workbench_browser_acceptance", "--expire-grant", expiring.id]);
  await assertBlocked(owner, "已到期");
  await capture(owner, "expired-authorization");
  assert.deepEqual(await owner.evaluate(() => Object.keys(localStorage)), []);
  assert.deepEqual(await operator.evaluate(() => Object.keys(localStorage)), []);
  assert.deepEqual(pageErrors, []);
  console.log("Edge owner: created and switched projects, durable grant and scope, no unauthorised or mismatched submit, authorized dispatch, revoked and expired grants blocked.");
  assert.equal((await operator.request.get(referenceUrl.href)).status(), 200, "joined operator can read the uploaded reference");
  await direct(operator, "GET", "/api/jobs/" + repeated.job.id, 200);
  await checkDownload(operator, operatorDownload);
  await operator.locator("#referenceImage").evaluate(image => image.decode());
  await capture(operator, "operator-edit-and-replay");
  console.log("Edge operator: protected reference preview, job details and private output download succeeded.");
}

(async () => {
  const browser = await chromium.launch({ executablePath, headless: true, args: ["--no-proxy-server"] });
  try {
    await scenario(browser);
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
