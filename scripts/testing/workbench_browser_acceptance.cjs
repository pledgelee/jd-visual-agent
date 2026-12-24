const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { readFileSync } = require("node:fs");
const { setTimeout: delay } = require("node:timers/promises");
const { createRequire } = require("node:module");
const { join, resolve } = require("node:path");

const frontendRequire = createRequire(resolve(__dirname, "../../frontend/package.json"));
const { chromium, errors } = frontendRequire("playwright-core");
const [, , origin, executablePath, reference, python, evidence, scenarioName] = process.argv;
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
  return { authorization, sent };
}

async function assertBlocked(page, reason) {
  const submit = button(page, "提交生成任务");
  await page.locator("#submitHint").filter({ hasText: reason }).waitFor();
  assert(await submit.isDisabled());
  const posted = page.waitForRequest(
    request => request.method() === "POST" && new URL(request.url()).pathname === "/api/jobs",
    { timeout: 500 },
  ).catch(error => {
    if (!(error instanceof errors.TimeoutError)) throw error;
    return null;
  });
  await field(page, "画面要求").press("Enter");
  await page.locator("#generationForm").dispatchEvent("submit");
  assert.equal(await posted, null, "blocked settings must not send a job request");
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

async function interruptedSubmission(page, clientStatus) {
  let accepted;
  const path = origin + "/api/jobs";
  const handler = async route => {
    if (route.request().method() !== "POST") return route.fallback();
    const response = await route.fetch();
    assert.equal(response.status(), 202, await response.text());
    accepted = { request: route.request().postDataJSON(), body: await response.json() };
    if (clientStatus) await route.fulfill({ status: clientStatus, json: { detail: "合成网关故障" } });
    else await route.abort();
  };
  await page.route(path, handler);
  try {
    await button(page, "提交生成任务").click();
    await page.locator("#notice").filter({ hasText: "提交结果未确认。请再次提交同一请求编号" }).waitFor();
  } finally {
    await page.unroute(path, handler);
  }
  assert.equal(accepted.body.created, true);
  return accepted;
}

async function replaySubmission(page, original) {
  const replay = await mutation(page, "/api/jobs", () => button(page, "提交生成任务").click(), 202);
  const repeated = await replay.json();
  assert.deepEqual(replay.request().postDataJSON(), original.request);
  assert.equal(repeated.created, false);
  assert.equal(repeated.job.id, original.body.job.id);
  await page.locator("#notice").filter({ hasText: "已返回原任务" }).waitFor();
  return repeated.job.id;
}

async function rejectedSubmission(page) {
  const path = origin + "/api/jobs";
  const reject = route => route.request().method() === "POST"
    ? route.fulfill({ status: 403, json: { detail: "合成提交拒绝" } }) : route.fallback();
  await page.route(path, reject);
  try {
    const response = await mutation(page, "/api/jobs", () => button(page, "提交生成任务").click(), 403);
    const notice = page.locator("#notice").filter({ hasText: "合成提交拒绝" });
    await notice.waitFor();
    assert.equal(await notice.textContent(), "合成提交拒绝");
    return response.request().postDataJSON();
  } finally {
    await page.unroute(path, reject);
  }
}

async function waitForJob(page, path, status) {
  const deadline = Date.now() + 25000;
  let job;
  do {
    job = await direct(page, "GET", path, 200);
    if (job.status === status) return job;
    await delay(250);
  } while (Date.now() < deadline);
  assert.fail("Expected " + status + ", got " + job.status);
}

async function projectHistory(owner, operator, member, newAccountPage) {
  await openWorkbench(owner);
  const project = await createProject(owner, "取消后恢复原图");
  const path = "/api/projects/" + project;
  await direct(owner, "POST", path + "/members", 201, { user_id: member.id });
  const { authorization, sent } = await grant(owner, project, 2, 2);
  const { job } = await direct(operator, "POST", "/api/jobs", 202, {
    project_id: project, provider_id: sent.provider_id, model: sent.model, modality: sent.modality,
    operation: sent.operation, size: sent.size, quality: sent.quality, count: 1,
    authorization_id: authorization.id, prompt: "合成原结果", idempotency_key: randomUUID(),
  });
  const jobPath = "/api/jobs/" + job.id;
  const failed = await waitForJob(operator, jobPath, "save_failed");
  assert.equal(failed.can_recover, true);
  assert.equal(failed.assets.length, 0);
  const detail = await direct(owner, "GET", path, 200);
  await direct(owner, "POST", path + "/cancel", 200, { expected_version: detail.project.version });
  execFileSync(python, ["-B", "-m", "scripts.testing.workbench_browser_acceptance", "--restore-private"]);
  await operator.context().close();
  const page = await newAccountPage({ width: 375, height: 900 });
  await login(page, "operator", operatorPassword, "operator");
  const operatorProjects = await direct(page, "GET", "/api/projects", 200);
  assert.deepEqual(operatorProjects.projects, []);
  await page.getByRole("button", { name: /历史.*1/ }).click();
  const list = await observe(page, "GET", path + "/jobs", () => page.getByText("取消后恢复原图", { exact: true }).click());
  assert.deepEqual((await list.json()).jobs.map(j => [j.id, j.status, j.can_recover]), [[job.id, "save_failed", true]]);
  await page.getByRole("heading", { name: "取消后恢复原图" }).waitFor();
  const history = page.getByRole("region", { name: "生成任务记录" });
  assert.equal(await history.count(), 1, "cancelled project detail must offer existing job history");
  const row = history.getByRole("listitem").filter({ hasText: job.id });
  await row.getByText("保存待恢复", { exact: true }).waitFor();
  const recover = button(row, "恢复保存已有结果");
  assert(await recover.isEnabled());
  assert.equal(await row.getByRole("link", { name: "任务事件" }).getAttribute("href"), "#/jobs/" + job.id + "/events");
  assert.equal(await page.getByRole("button", { name: /提交生成|创建授权|继续修改|取消排队|上传/ }).count(), 0);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await capture(page, "cancelled-before-recovery");
  const result = await mutation(page, jobPath + "/recover", () => recover.click(), 200);
  assert.equal((await result.json()).action, "save_existing_response");
  const saved = await waitForJob(page, jobPath, "succeeded");
  await button(history, "刷新任务").click();
  await row.getByText("已完成", { exact: true }).waitFor();
  assert.equal(await recover.count(), 0);
  assert.equal(saved.id, job.id);
  assert.equal(saved.remote_id, failed.remote_id);
  assert.deepEqual(saved.usage, failed.usage);
  assert.equal(saved.assets.length, 1);
  await row.getByRole("img").evaluate(image => image.decode());
  const download = row.getByRole("link", { name: "下载原图" });
  const href = await download.getAttribute("href");
  assert.equal(href, saved.assets[0].url + "?download=true");
  await checkDownload(page, download);
  const [file] = await Promise.all([page.waitForEvent("download"), download.click()]);
  assert.deepEqual(readFileSync(await file.path()), readFileSync(reference));
  await capture(page, "cancelled-after-recovery");
  await observe(page, "GET", jobPath + "/events", () => row.getByRole("link", { name: "任务事件" }).click());
  await page.goBack();
  await download.waitFor();
  const selector = await observe(owner, "GET", "/api/projects", () => openWorkbench(owner));
  assert.deepEqual((await selector.json()).projects, []);
  assert.deepEqual(await readProjectOptions(owner), ["请选择项目"]);
  await direct(owner, "DELETE", path + "/members/" + member.id, 200);
  await observe(page, "GET", path + "/jobs", () => button(history, "刷新任务").click(), 403);
  await page.getByRole("alert").waitFor();
  assert.equal(await history.count(), 0);
  await direct(page, "POST", jobPath + "/recover", 403);
  await direct(page, "GET", href, 404);
  await direct(page, "GET", jobPath + "/events", 403);
  assert.equal((await direct(page, "GET", "/api/me/tasks?view=history", 200)).total, 0);
  console.log("Edge", page.context().browser().version(), "history: fresh member session recovered the original job, downloaded matching PNG, opened events, then lost access upon removal.");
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
  await owner.getByRole("link", { name: "账号设置" }).click();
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

  if (scenarioName === "history") {
    await projectHistory(owner, operator, member, newAccountPage);
    assert.deepEqual(pageErrors, []);
    return;
  }

  await openWorkbench(owner);
  assert.deepEqual(await field(owner, "媒体类型").locator("option").allTextContents(), ["图片"]);
  assert.match(await owner.locator("#modelHint").textContent(), /已验证/);
  assert.match(await owner.locator("#modelHint").textContent(), /价目未知/);
  assert.match(await owner.locator("#modelHint").textContent(), /条款已核验/);
  await field(owner, "模型").selectOption("same-id");
  assert.match(await owner.locator("#modelHint").textContent(), /配置组合待验证/);
  assert.equal(await field(owner, "质量").inputValue(), "medium");
  assert.equal(await field(owner, "张数").locator("option").count(), 1);
  await field(owner, "服务商").selectOption("qa-simulated");
  await field(owner, "模型").selectOption("same-id");
  assert.equal(await field(owner, "质量").inputValue(), "low");
  const refreshed = await mutation(owner, "/api/providers/qa-simulated/refresh-models",
    () => button(owner, "刷新目录").click(), 200);
  assert.equal((await refreshed.json()).providers.length, 1);
  await owner.locator("#refreshModels:enabled").waitFor();
  assert.equal(await field(owner, "模型").inputValue(), "same-id");
  await field(owner, "服务商").selectOption("qa-authorized");
  await field(owner, "模型").selectOption("qa-authorized-model");
  await field(owner, "质量").selectOption("low");
  await capture(owner, "provider-capabilities");
  console.log("T-22 Edge: scoped refresh, same ID in two services, terms, unknown price and parameter limits.");
  assert.deepEqual(await readProjectOptions(owner), ["请选择项目"]);
  const joined = await createProject(owner, "已加入项目");
  const other = await createProject(owner, "负责人专用项目");
  const { authorization: otherGrant, sent: otherApproval } = await grant(owner, other, 1, 1);
  assert.deepEqual((await readProjectOptions(owner)).sort(), ["已加入项目", "负责人专用项目", "请选择项目"].sort());
  await openWorkbench(operator);
  assert.equal(await button(operator, "刷新目录").count(), 0);
  await direct(operator, "POST", "/api/providers/qa-authorized/refresh-models", 403);
  await operator.getByText("请创建一个项目。").waitFor();
  assert.deepEqual(await readProjectOptions(operator), ["请选择项目"]);
  assert.equal(await operator.getByRole("link", { name: "项目时间线", exact: true }).count(), 0);
  assert(await button(operator, "创建项目").isVisible());
  await direct(owner, "POST", `/api/projects/${joined}/members`, 201, { user_id: member.id });
  await openWorkbench(operator);
  assert.deepEqual(await readProjectOptions(operator), ["请选择项目", "已加入项目"]);
  await field(operator, "选择项目").selectOption(joined);
  const { projects: [operatorProject] } = await direct(operator, "GET", "/api/projects", 200);
  assert.equal(operatorProject.id, joined);
  assert(operatorProject.allowed_actions.includes("authorization.read"));
  assert(!operatorProject.allowed_actions.includes("approval.budget"));
  assert.equal(operatorProject.denial_reasons["approval.budget"], "owner_required");
  await operator.locator("#authorizationManageHint").filter({ hasText: "仅店铺负责人可执行此操作" }).waitFor();
  assert(await field(operator, "选择授权").isVisible());
  assert.equal(await button(operator, "创建授权").count(), 0);
  const path = `/api/projects/${joined}/authorizations`;
  const formalPayload = {
    project_id: joined, provider_id: "qa-authorized", model: "qa-authorized-model", modality: "image",
    operation: "generate", size: "1024x1024", quality: "medium", count: 2, reference_asset_id: null,
    prompt: "负责人退出后运营使用合成授权",
  };
  await field(operator, "画面要求").fill(formalPayload.prompt);
  await assertBlocked(operator, "尚无服务调用授权");
  assert.deepEqual(await direct(operator, "GET", path, 200), {
    authorizations: [], allowed_actions: ["authorization.read"],
  });
  await direct(operator, "POST", "/api/jobs", 403, { ...formalPayload, idempotency_key: randomUUID() });
  await capture(operator, "no-authorization");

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

  const first = await interruptedSubmission(operator);
  assert.equal(first.request.project_id, joined);
  assert.equal(first.request.reference_asset_id, referenceId);
  assert.equal(first.request.authorization_id, undefined);
  const editJobId = await replaySubmission(operator, first);
  const operatorDownload = await completed(operator, editJobId);
  assert.equal(operator.viewportSize().width, 375);
  assert.equal((await operator.request.get(referenceUrl.href)).status(), 200, "joined operator can read the uploaded reference");
  await direct(operator, "GET", "/api/jobs/" + editJobId, 200);
  await checkDownload(operator, operatorDownload);
  await operator.locator("#referenceImage").evaluate(image => image.decode());
  await capture(operator, "operator-edit-and-replay");
  console.log("Edge operator: scoped upload and edit, cross-project 403, protected reference and download, retry returned the same job.");

  await field(owner, "选择项目").selectOption(joined);
  await field(owner, "质量").selectOption(formalPayload.quality);
  await field(owner, "张数").selectOption(String(formalPayload.count));
  const { authorization: approved, sent: approvalRequest } = await grant(owner, joined, 1, 2);
  const listing = await direct(owner, "GET", path, 200);
  assert.deepEqual(listing.allowed_actions, ["authorization.read", "approval.budget"]);
  assert.deepEqual(listing.authorizations.map(grant => grant.id), [approved.id]);
  await direct(operator, "POST", path, 403, approvalRequest);
  await direct(operator, "POST", path + "/" + approved.id + "/revoke", 403);

  await field(owner, "生成方式").selectOption("edit");
  await mutation(owner, "/api/assets", () => field(owner, "参考图").setInputFiles(reference));
  await owner.locator("#referencePreview").waitFor();
  await field(owner, "选择项目").selectOption(other);
  await owner.locator("#referencePreview").waitFor({ state: "hidden" });
  const ownerGrants = field(owner, "选择授权");
  await ownerGrants.locator(`option[value="${otherGrant.id}"]`).waitFor({ state: "attached" });
  assert.equal(await ownerGrants.locator(`option[value="${approved.id}"]`).count(), 0);
  await field(owner, "选择项目").selectOption(joined);
  await ownerGrants.locator(`option[value="${approved.id}"]`).waitFor({ state: "attached" });
  assert.equal(await ownerGrants.inputValue(), "");
  assert.equal(await field(owner, "参考图").inputValue(), "");
  await field(owner, "生成方式").selectOption("generate");
  const { authorization: laterRevoked } = await grant(owner, joined, 2, 4);
  const { authorization: revoked } = await grant(owner, joined, 2, 2);
  const { authorization: expired } = await grant(owner, joined, 2, 2);
  assert.equal((await direct(owner, "POST", path + "/" + revoked.id + "/revoke", 200)).status, "revoked");
  execFileSync(python, ["-B", "-m", "scripts.testing.workbench_browser_acceptance", "--expire-grant", expired.id]);
  assert.deepEqual(await owner.evaluate(() => Object.keys(localStorage)), []);

  await owner.goto(origin + "/app");
  await mutation(owner, "/api/auth/logout", () => button(owner, "退出").click(), 200);
  await owner.getByRole("heading", { name: "登录店铺" }).waitFor();
  assert.equal((await owner.request.get(origin + "/api/auth/session")).status(), 401);

  await openWorkbench(operator);
  await field(operator, "选择项目").selectOption(joined);
  const grants = field(operator, "选择授权");
  const operatorListing = await direct(operator, "GET", path, 200);
  assert.deepEqual(operatorListing.allowed_actions, ["authorization.read"]);
  assert.deepEqual(Object.fromEntries(operatorListing.authorizations.map(grant => [grant.id, grant.status])), {
    [approved.id]: "approved", [laterRevoked.id]: "approved", [revoked.id]: "revoked", [expired.id]: "expired",
  });
  assert(operatorListing.authorizations.every(grant => grant.project_id === joined));
  await direct(operator, "GET", `/api/projects/${other}/authorizations`, 403);
  await direct(operator, "POST", "/api/jobs", 403, {
    ...formalPayload, quality: otherApproval.quality, count: otherApproval.scope.count,
    authorization_id: otherGrant.id, idempotency_key: randomUUID(),
  });
  await grants.locator(`option[value="${approved.id}"]`).waitFor({ state: "attached" });
  assert.equal(await grants.locator(`option[value="${otherGrant.id}"]`).count(), 0);
  assert.equal(await grants.inputValue(), "");
  await field(operator, "画面要求").fill(formalPayload.prompt);
  await field(operator, "质量").selectOption(formalPayload.quality);
  await field(operator, "张数").selectOption(String(formalPayload.count));
  await assertBlocked(operator, "请选择一份有效的负责人授权");

  for (const [grant, reason, screenshot] of [
    [revoked, "已撤回", "revoked-authorization"],
    [expired, "已到期", "expired-authorization"],
  ]) {
    await grants.selectOption(grant.id);
    await assertBlocked(operator, reason);
    await direct(operator, "POST", "/api/jobs", 403, {
      ...formalPayload, authorization_id: grant.id, idempotency_key: randomUUID(),
    });
    await capture(operator, screenshot);
  }
  await grants.selectOption(approved.id);
  const summary = operator.locator("#authorizationSummary");
  await summary.getByText(approved.id, { exact: true }).waitFor();
  for (const label of ["模型", "尺寸", "质量", "调用上限", "图片上限", "到期时间"]) {
    await summary.getByText(label, { exact: true }).waitFor();
  }
  const disallowedSize = "1536x1024";
  await field(operator, "尺寸").selectOption(disallowedSize);
  await assertBlocked(operator, "超出所选授权");
  await direct(operator, "POST", "/api/jobs", 403, {
    ...formalPayload, size: disallowedSize, authorization_id: approved.id, idempotency_key: randomUUID(),
  });
  await field(operator, "尺寸").selectOption(formalPayload.size);
  await capture(operator, "approved-scope");
  const submitted = await interruptedSubmission(operator);
  const { idempotency_key, ...sent } = submitted.request;
  assert.match(idempotency_key, /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/);
  assert.deepEqual(sent, { ...formalPayload, authorization_id: approved.id });
  const formalDownload = await completed(operator, submitted.body.job.id);
  await checkDownload(operator, formalDownload);

  const submitHint = operator.locator("#submitHint");
  const prompt = field(operator, "画面要求");
  await summary.getByText("额度已用完", { exact: true }).waitFor();
  await submitHint.filter({ hasText: "再次提交同一请求编号" }).waitFor();
  await capture(operator, "exhausted-authorization-replay");
  await prompt.fill("更改提示词后属于新请求");
  await assertBlocked(operator, "额度已用完");
  await prompt.fill(formalPayload.prompt);
  assert.deepEqual(await rejectedSubmission(operator), submitted.request);
  await replaySubmission(operator, submitted);
  await direct(operator, "POST", "/api/jobs", 403, { ...sent, idempotency_key: randomUUID() });

  await grants.selectOption(laterRevoked.id);
  const rejected = await rejectedSubmission(operator);

  const pending = await interruptedSubmission(operator, 503);
  assert.notEqual(pending.request.idempotency_key, rejected.idempotency_key);
  assert.deepEqual(pending.request, { ...sent, authorization_id: laterRevoked.id, idempotency_key: pending.request.idempotency_key });
  await completed(operator, pending.body.job.id);
  await login(owner, "owner", ownerPassword, "owner");
  const revokedResult = await direct(owner, "POST", path + "/" + laterRevoked.id + "/revoke", 200);
  assert.equal(revokedResult.status, "revoked");
  await summary.getByText("已撤回", { exact: true }).waitFor();
  await submitHint.filter({ hasText: "再次提交同一请求编号" }).waitFor();
  await capture(operator, "revoked-authorization-replay");
  await replaySubmission(operator, pending);
  await direct(operator, "POST", "/api/jobs", 403, { ...pending.request, idempotency_key: randomUUID() });
  await button(operator, "新建任务").click();
  await assertBlocked(operator, "已撤回");

  const projectEventPath = `/projects/${joined}/timeline`;
  const projectEventLink = operator.getByRole("link", { name: "项目时间线", exact: true });
  const jobId = submitted.body.job.id;
  const jobEventPath = `/jobs/${jobId}/events`;
  const jobEventLink = operator.locator(`[data-job-id="${jobId}"]`).getByRole("link", { name: "任务事件", exact: true });
  assert.equal(await projectEventLink.getAttribute("href"), "/app#" + projectEventPath);
  assert.equal(await jobEventLink.getAttribute("href"), "/app#" + jobEventPath);

  const projectEvents = await observe(operator, "GET", "/api" + projectEventPath, () => projectEventLink.click());
  assert.equal(new URL(operator.url()).hash, "#" + projectEventPath);
  const timeline = (await projectEvents.json()).items;
  assert(timeline.some(item => item.action === "project_updated" && item.object_id === joined));
  assert(timeline.every(item => item.project_id === joined));
  await operator.getByRole("heading", { name: "更新项目", exact: true }).waitFor();
  await capture(operator, "project-timeline");
  await openWorkbench(operator);
  await field(operator, "选择项目").selectOption(joined);
  const jobEvents = await observe(operator, "GET", "/api" + jobEventPath, () => jobEventLink.click());
  assert.equal(new URL(operator.url()).hash, "#" + jobEventPath);
  const events = (await jobEvents.json()).items;
  for (const action of ["created", "submitted", "responded", "saved"]) {
    assert(events.some(item => item.action === action), "missing formal job event " + action);
  }
  assert(events.every(item => item.project_id === joined && item.object_id === jobId));
  await operator.getByRole("heading", { name: "保存产物", exact: true }).waitFor();
  await capture(operator, "formal-job-events");
  console.log("Edge operator: workbench links opened the joined project's timeline and the formal job's recorded events.");

  await operator.setViewportSize({ width: 1280, height: 2400 });
  await openWorkbench(operator);
  const auth = await observe(operator, "GET", path, () => field(operator, "选择项目").selectOption(joined));
  assert.equal(await auth.request().headerValue("x-jd-workbench-poll"), null);
  const { sessions } = await direct(operator, "GET", "/api/auth/sessions", 200);
  const currentSession = sessions.find(session => session.current);
  assert(currentSession);
  const age = phase => execFileSync(python, ["-B", "-m", "scripts.testing.account_browser_acceptance",
    "--age-session", currentSession.id, phase]);
  age("before");
  await checkDownload(operator, operatorDownload);
  age("cross");
  assert.equal((await operator.request.get(origin + "/api/auth/session")).status(), 200,
    "interactive download must renew idle activity");

  const waitForPolls = status => Promise.all(["/api/jobs", path].map(pollPath => operator.waitForResponse(async response =>
    new URL(response.url()).pathname === pollPath && response.request().method() === "GET" &&
    response.status() === status && await response.request().headerValue("x-jd-workbench-poll") === "1",
  )));
  age("before");
  await waitForPolls(200);
  const backgroundPrompt = "同项目成员生成的合成预览";
  const { job: backgroundJob } = await direct(owner, "POST", "/api/jobs", 202, {
    ...formalPayload, provider_id: "qa-simulated", model: "qa-simulated-model",
    quality: "low", count: 1, prompt: backgroundPrompt, idempotency_key: randomUUID(),
  });
  const backgroundCard = operator.locator(`[data-job-id="${backgroundJob.id}"]`);
  const preview = backgroundCard.getByRole("img", { name: backgroundPrompt, exact: true });
  await preview.waitFor();
  await preview.evaluate(image => image.decode());

  age("cross");
  assert.equal((await operator.request.get(origin + "/api/auth/session")).status(), 401,
    "automatic output preview must preserve the original idle deadline");
  await operator.getByRole("heading", { name: "登录店铺" }).waitFor();
  await capture(operator, "idle-workbench-expired");
  console.log("Edge operator: passive job and authorization polls and a newly rendered output respected the original idle deadline.");

  assert.deepEqual(await operator.evaluate(() => Object.keys(localStorage)), []);
  assert.deepEqual(pageErrors, []);
  console.log("Edge operator: initial denial clears the key; a refused replay retains it. Lost and 503 responses replayed exact formal jobs after exhaustion and revocation. New requests were blocked.");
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
