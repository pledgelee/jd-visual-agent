const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { createRequire } = require("node:module");
const { resolve } = require("node:path");

const frontendRequire = createRequire(resolve(__dirname, "../../frontend/package.json"));
const { chromium } = frontendRequire("playwright-core");
const [, , origin, executablePath, python] = process.argv;
const ownerPassword = "Local-Owner-Password-1";
const operatorPassword = "Local-Operator-Password-1";
const resetPassword = "Local-Operator-Password-2";

const button = (scope, name) => scope.getByRole("button", { name, exact: true });
const heading = (page, name) => page.getByRole("heading", { name, exact: true });
const panel = (page, name) => page.locator("section").filter({ has: heading(page, name) });
const row = (page, name) => page.getByRole("row").filter({ hasText: name });
const field = (scope, name) => scope.getByLabel(name, { exact: true });

async function http(page, method, path, action, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse((res) => res.url() === origin + path && res.request().method() === method),
    action(),
  ]);
  const body = await response.json();
  assert.equal(response.status(), status, `${method} ${path}: ${body.code ?? response.status()}`);
  const request = response.request();
  const sent = method === "POST" ? request.postDataJSON() : null;
  if (method === "POST") {
    assert.equal(await request.headerValue("origin"), origin);
    assert.match((await request.headerValue("x-jd-session")) ?? "", /^[0-9a-f]{64}$/);
    assert.match((await request.headerValue("content-type")) ?? "", /^application\/json/);
  }
  return { body, sent };
}

const post = (page, path, action, status) => http(page, "POST", path, action, status);
const get = (page, path, action, status) => http(page, "GET", path, action, status);

async function authCookie(context) {
  const cookie = (await context.cookies(origin)).find(({ name }) => name === "jd_session");
  assert(cookie?.httpOnly && cookie.secure && cookie.sameSite === "Strict");
  return cookie.value;
}

async function fillNewPassword(scope, password) {
  await field(scope, "新密码").fill(password);
  await field(scope, "再次输入新密码").fill(password);
}

async function fillSetup(page) {
  await heading(page, "首次设置").waitFor();
  await field(page, "初始化码").fill(process.env.JD_SETUP_CODE);
  await field(page, "店铺名称").fill("Browser Test Store");
  await field(page, "登录名").fill("owner");
  await field(page, "显示名").fill("Test Owner");
  await fillNewPassword(page, ownerPassword);
}

async function login(page, username, password, role, retryBootstrap = false) {
  await heading(page, "登录店铺").waitFor();
  await field(page, "登录名").fill(username);
  await field(page, "密码").fill(password);
  const submit = () => button(page, "登录").click();
  let body;
  if (retryBootstrap) {
    const [denied, bootstrap, retried] = await Promise.all([
      post(page, "/api/auth/login", submit, 403),
      get(page, "/api/setup", async () => {}),
      page.waitForResponse((res) => res.url() === origin + "/api/auth/login" &&
        res.request().method() === "POST" && res.status() === 200),
    ]);
    assert.equal(denied.body.code, "csrf_invalid");
    assert.equal(await retried.request().headerValue("x-jd-session"), bootstrap.body.csrf_token);
    body = await retried.json();
  } else {
    ({ body } = await post(page, "/api/auth/login", submit, role ? 200 : 401));
  }
  if (role) {
    assert.equal(body.user.role, role);
    await button(page, "退出").waitFor();
    await heading(page, "我的任务").waitFor();
    await page.getByRole("link", { name: "账号设置" }).click();
    return body.user;
  }
  assert.equal(body.code, "invalid_credentials");
  await page.getByRole("alert").filter({ hasText: "账号或密码无效" }).waitFor();
  await heading(page, "登录店铺").waitFor();
}

async function returnToLogin(page, method, path, click, status = 200) {
  const previous = await authCookie(page.context());
  const trail = [];
  const record = (request) => {
    const pathname = new URL(request.url()).pathname;
    if (pathname.startsWith("/api/")) trail.push(request.method() + " " + pathname);
  };
  page.on("request", record);
  try {
    const [result, setup] = await Promise.all([
      http(page, method, path, click, status),
      get(page, "/api/setup", async () => {}),
    ]);
    assert(setup.body.initialized);
    await heading(page, "登录店铺").waitFor();
    assert.match(page.url(), /\/app#\/login$/);
    const current = await authCookie(page.context());
    if (path === "/api/setup") {
      assert(current === previous, "setup should keep the guest bootstrap cookie");
    } else {
      assert(current !== previous, "expected a fresh bootstrap cookie after the session ends");
    }
    const start = trail.indexOf(method + " " + path);
    assert(start >= 0);
    assert.deepEqual(trail.slice(start + 1), ["GET /api/setup"]);
    return result;
  } finally {
    page.off("request", record);
  }
}

async function confirm(page, scope, label, path, password, status = 200) {
  const input = field(scope, "当前密码");
  assert.equal(await input.getAttribute("type"), "password");
  await input.fill(password);
  const click = () => button(scope, label).click();
  if (status !== 200) return post(page, "/api/auth/reauthenticate", click, status);
  const [result, verification] = await Promise.all([
    post(page, path, click),
    post(page, "/api/auth/reauthenticate", async () => {}),
  ]);
  assert(verification.sent.password === password);
  return result;
}

async function issued(page, scope, label, path) {
  const { body, sent } = await post(page, path, () => button(scope, label).click());
  assert.match(sent.token, /^[0-9a-f]{64}$/);
  assert(!JSON.stringify(body).includes(sent.token), "server echoed an issued token");
  const display = page.locator(".account-token");
  await display.waitFor();
  assert(await display.textContent() === sent.token, "displayed token differs from accepted request");
  return { member: body.member, token: sent.token, version: sent.expected_version };
}

async function redeem(page, kind, token, password, status = 200) {
  const invite = kind === "invite";
  const label = invite ? "激活账号" : "重置密码";
  await field(page, invite ? "邀请码" : "重置码").fill(token);
  await fillNewPassword(page, password);
  const { body } = await post(page, invite ? "/api/invitations/accept" : "/api/auth/reset-password",
    () => button(page, label).click(), status);
  if (status === 200) {
    assert(body.ok);
    await heading(page, "登录店铺").waitFor();
  } else {
    assert.equal(body.code, invite ? "invitation_invalid" : "reset_invalid");
    await page.getByRole("alert").filter({ hasText: "已失效" }).waitFor();
  }
}

async function scenario(browser) {
  const errors = [];
  async function open(beforeNavigate, context) {
    context ??= await browser.newContext({ ignoreHTTPSErrors: true });
    const page = await context.newPage();
    page.setDefaultTimeout(8_000);
    page.on("pageerror", (error) => errors.push(error.message));
    if (beforeNavigate) await beforeNavigate(page);
    await page.goto(origin + "/");
    return page;
  }

  const owner = await open();
  assert.equal(new URL(owner.url()).pathname, "/app");
  const staleSetup = await open((page) => page.route(origin + "/api/setup", (route) => route.abort(), { times: 1 }));
  await staleSetup.getByRole("alert").waitFor();
  assert.equal(await button(staleSetup, "创建店铺").count(), 0);
  await get(staleSetup, "/api/setup", () => button(staleSetup, "重试连接").click());
  await fillSetup(staleSetup);
  await fillSetup(owner);
  await returnToLogin(owner, "POST", "/api/setup", () => button(owner, "创建店铺").click());
  const duplicate = await returnToLogin(staleSetup, "POST", "/api/setup",
    () => button(staleSetup, "创建店铺").click(), 409);
  assert.equal(duplicate.body.code, "already_initialized");
  await staleSetup.context().close();
  await login(owner, "owner", "incorrect-password", null);
  const ownerUser = await login(owner, "owner", ownerPassword, "owner");

  const firstTab = await open();
  await heading(firstTab, "登录店铺").waitFor();
  const guestCookie = await authCookie(firstTab.context());
  const secondTab = await open((page) => page.clock.install(), firstTab.context());
  await heading(secondTab, "登录店铺").waitFor();
  assert(await authCookie(firstTab.context()) === guestCookie, "opening a guest tab rotated the cookie");
  await login(firstTab, "owner", ownerPassword, "owner");
  const [otherLogin, sessions] = await Promise.all([
    login(secondTab, "owner", ownerPassword, "owner", true),
    get(secondTab, "/api/auth/sessions", async () => {}),
  ]);
  assert.equal(otherLogin.id, ownerUser.id);
  const [navigation] = await Promise.all([
    firstTab.waitForResponse((res) => res.url() === origin + "/generation" && res.request().isNavigationRequest()),
    firstTab.getByRole("link", { name: "生图工作台", exact: true }).click(),
  ]);
  assert.equal(navigation.status(), 200);
  await heading(firstTab, "生图工作台").waitFor();
  await firstTab.close();

  const currentSession = sessions.body.sessions.find(({ current }) => current);
  assert(currentSession);
  const age = (phase) => execFileSync(python, ["-B", "-m", "scripts.testing.account_browser_acceptance",
    "--age-session", currentSession.id, phase]);
  await secondTab.bringToFront();
  assert.equal(await secondTab.evaluate(() => document.hidden), false);
  age("before");
  const beforeIdle = await get(secondTab, "/api/auth/session", () => secondTab.clock.fastForward(30_000));
  assert.equal(beforeIdle.body.user.id, ownerUser.id);
  age("cross");
  const expired = await returnToLogin(secondTab, "GET", "/api/auth/session", () => secondTab.clock.fastForward(30_000), 401);
  assert.equal(expired.body.code, "login_required");
  await secondTab.context().close();
  console.log("Shared guest tabs signed in, root navigation reached the workbench, and idle polling respected 12 hours.");

  const add = panel(owner, "新增运营成员");
  async function fillMember() {
    await field(add, "登录名").fill("operator");
    await field(add, "显示名").fill("Test Operator");
  }
  await fillMember();
  const first = await issued(owner, add, "创建邀请", "/api/members");
  await button(owner, "关闭凭证").click();
  await fillMember();
  const denied = await post(owner, "/api/members", () => button(add, "创建邀请").click(), 409);
  assert.equal(denied.body.code, "username_taken");
  await add.getByRole("alert").waitFor();
  assert.equal(await owner.locator(".account-token").count(), 0);

  const operatorRow = row(owner, "Test Operator");
  const memberPath = `/api/members/${first.member.id}`;
  const rotated = await issued(owner, operatorRow, "重新发放邀请", memberPath + "/invite");
  assert(rotated.token !== first.token && rotated.version === first.member.version);
  await post(owner, memberPath + "/revoke-invitation", () => button(operatorRow, "撤销邀请码").click());
  await owner.locator(".account-token").waitFor({ state: "hidden" });
  const usable = await issued(owner, operatorRow, "重新发放邀请", memberPath + "/invite");

  const operator = await open();
  await operator.getByRole("link", { name: "首次使用，接受邀请" }).click();
  await redeem(operator, "invite", first.token, operatorPassword, 410);
  await redeem(operator, "invite", rotated.token, operatorPassword, 410);
  await redeem(operator, "invite", usable.token, operatorPassword);
  await operator.getByRole("link", { name: "首次使用，接受邀请" }).click();
  await redeem(operator, "invite", usable.token, operatorPassword, 410);
  await operator.getByRole("link", { name: "返回登录" }).click();
  await login(operator, "operator", operatorPassword, "operator");
  await operator.getByText("成员管理仅向负责人开放。", { exact: false }).waitFor();
  assert.equal(await heading(operator, "成员管理").count(), 0);
  assert.equal((await operator.context().request.get(origin + "/api/members")).status(), 403);
  assert.equal(await row(owner, "Test Owner").getByRole("button").count(), 0);
  assert.equal((await owner.context().request.get(origin + "/generation")).status(), 200);

  await get(owner, "/api/members", () => button(owner, "刷新账号状态").click());
  const resetFirst = await issued(owner, operatorRow, "发放重置码", memberPath + "/reset-password");
  const resetRotated = await issued(owner, operatorRow, "发放重置码", memberPath + "/reset-password");
  assert(resetFirst.token !== resetRotated.token);
  await post(owner, memberPath + "/revoke-reset", () => button(operatorRow, "撤销重置码").click());
  const resetUsable = await issued(owner, operatorRow, "发放重置码", memberPath + "/reset-password");
  const recovery = await open();
  await recovery.getByRole("link", { name: "忘记密码" }).click();
  await redeem(recovery, "reset", resetFirst.token, resetPassword, 410);
  await redeem(recovery, "reset", resetRotated.token, resetPassword, 410);
  await redeem(recovery, "reset", resetUsable.token, resetPassword);
  await recovery.getByRole("link", { name: "忘记密码" }).click();
  await redeem(recovery, "reset", resetUsable.token, resetPassword, 410);
  await returnToLogin(operator, "GET", "/api/auth/session", () => button(operator, "刷新账号状态").click(), 401);
  await login(operator, "operator", resetPassword, "operator");

  await get(owner, "/api/members", () => button(owner, "刷新账号状态").click());
  const assignment = execFileSync(python, ["-B", "-m", "scripts.testing.account_browser_acceptance", "--seed-member", first.member.id],
    { encoding: "utf8" }).trim();
  const impact = await get(owner, memberPath + "/impact", () => button(operatorRow, "停用").click());
  assert.deepEqual(impact.body.assignments, [{ id: assignment, kind: "todo" }]);
  const disabling = panel(owner, "停用 Test Operator");
  await disabling.getByText(assignment, { exact: false }).waitFor();
  assert.equal(await button(disabling, "确认停用").count(), 0);
  await field(disabling, "待办接收人").selectOption(ownerUser.id);
  const reassigned = await confirm(owner, disabling, "转交待办", memberPath + "/reassign", ownerPassword);
  assert.equal(reassigned.sent.target_id, ownerUser.id);
  const assignedToOwner = await owner.context().request.get(`${origin}/api/members/${ownerUser.id}/impact`);
  assert.equal(assignedToOwner.status(), 200);
  assert.deepEqual((await assignedToOwner.json()).assignments, impact.body.assignments);
  const disabled = await confirm(owner, disabling, "确认停用", memberPath + "/disable", ownerPassword);
  assert.equal(disabled.sent.expected_version, reassigned.body.member.version);
  assert.equal(disabled.body.member.status, "disabled");
  await returnToLogin(operator, "GET", "/api/auth/session", () => button(operator, "刷新账号状态").click(), 401);
  await login(operator, "operator", resetPassword, null);
  await button(operatorRow, "重新启用").click();
  const enabled = await confirm(owner, panel(owner, "重新启用 Test Operator"), "确认启用", memberPath + "/enable", ownerPassword);
  assert.equal(enabled.body.member.status, "active");
  await login(operator, "operator", resetPassword, "operator");

  const initiating = panel(owner, "移交给 Test Operator");
  const ownerTransfer = panel(owner, "负责人移交");
  const targetTransfer = panel(operator, "负责人移交");
  async function requestTransfer(testCancel = false) {
    await button(operatorRow, "发起移交").click();
    if (testCancel) {
      await button(initiating, "取消").click();
      await initiating.waitFor({ state: "hidden" });
      assert.equal(await ownerTransfer.count(), 0);
      await button(operatorRow, "发起移交").click();
      const wrong = await confirm(owner, initiating, "确认发起移交", "/api/owner-transfers", "incorrect-password", 401);
      assert.equal(wrong.body.code, "invalid_credentials");
      await initiating.getByRole("alert").waitFor();
    }
    const { body } = await confirm(owner, initiating, "确认发起移交", "/api/owner-transfers", ownerPassword);
    await button(ownerTransfer, "取消移交").waitFor();
    assert.equal(await button(ownerTransfer, "接受移交").count(), 0);
    await get(operator, "/api/auth/session", () => operator.evaluate(() => window.dispatchEvent(new Event("focus"))));
    await button(targetTransfer, "接受移交").waitFor();
    assert.equal(await button(targetTransfer, "取消移交").count(), 0);
    return `/api/owner-transfers/${body.transfer.id}`;
  }
  const cancelled = await requestTransfer(true);
  await get(owner, memberPath + "/impact", () => button(operatorRow, "停用").click());
  await disabling.getByText("请先在“负责人移交”中取消请求。", { exact: false }).waitFor();
  assert.equal(await button(disabling, "确认停用").count(), 0);
  await button(ownerTransfer, "取消移交").click();
  assert.deepEqual((await confirm(owner, ownerTransfer, "确认取消移交", cancelled + "/cancel", ownerPassword)).sent, {});
  await ownerTransfer.waitFor({ state: "hidden" });
  await get(operator, "/api/auth/session", () => button(operator, "刷新账号状态").click());
  await targetTransfer.waitFor({ state: "hidden" });
  // Close the now-unblocked disable form before requesting another transfer.
  await button(disabling, "取消").click();
  const accepted = await requestTransfer();
  await button(targetTransfer, "接受移交").click();
  await button(targetTransfer, "取消").click();
  await button(targetTransfer, "接受移交").click();
  await field(targetTransfer, "当前密码").fill(resetPassword);
  const { sent } = await returnToLogin(operator, "POST", accepted + "/accept",
    () => button(targetTransfer, "接受移交并重新登录").click());
  assert.deepEqual(sent, {});
  await returnToLogin(owner, "GET", "/api/auth/session", () => button(owner, "刷新账号状态").click(), 401);
  await login(owner, "owner", ownerPassword, "operator");
  await login(operator, "operator", resetPassword, "owner");

  const another = await open();
  await login(another, "operator", resetPassword, "owner");
  const status = await get(operator, "/api/auth/sessions", () => button(operator, "刷新账号状态").click());
  const other = status.body.sessions.find((item) => !item.current);
  assert(other);
  const revoked = await post(operator, `/api/auth/sessions/${other.id}/revoke`, () => button(operator, "退出会话").click());
  assert.deepEqual(revoked.sent, {});
  await returnToLogin(another, "GET", "/api/auth/session", () => another.evaluate(() => window.dispatchEvent(new Event("focus"))), 401);

  const personal = panel(operator, "个人设置");
  const changedPassword = "Local-Operator-Password-3";
  await field(personal, "当前密码").fill(resetPassword);
  await fillNewPassword(personal, changedPassword);
  await returnToLogin(operator, "POST", "/api/auth/change-password", () => button(personal, "修改密码").click());
  await login(operator, "operator", changedPassword, "owner");
  const logout = await returnToLogin(operator, "POST", "/api/auth/logout", () => button(operator, "退出").click());
  assert.deepEqual(logout.sent, {});
  await login(operator, "operator", changedPassword, "owner");
  assert.deepEqual(errors, []);
  console.log("Chromium clicked setup, login, invitation and reset rotation/revocation, assignment transfer, disable/enable, owner transfer, session revocation, password change and logout.");
}

(async () => {
  const browser = await chromium.launch({ executablePath, headless: true, args: ["--no-proxy-server"] });
  try {
    await scenario(browser);
    console.log(`Browser version ${browser.version()}.`);
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
