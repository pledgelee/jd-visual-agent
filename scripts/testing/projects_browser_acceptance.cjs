const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { createRequire } = require("node:module");
const { join, resolve } = require("node:path");
const { chromium } = createRequire(resolve(__dirname, "../../frontend/package.json"))("playwright-core");
const [, , origin, executablePath, , evidence] = process.argv;
const password = "Projects-Synthetic-Only-1";
const button = (p, name) => p.getByRole("button", { name, exact:true });
const field = (p, name) => p.getByLabel(name, { exact:true });
const link = (p, name) => p.getByRole("link", { name, exact:true });
const heading = (p, name) => p.getByRole("heading", {name, exact:true}).waitFor();
const errors = [];

async function capture(page, name) {
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "horizontal overflow: " + name);
  if (evidence) await page.screenshot({path: join(evidence, name + ".png"), fullPage:true});
}

async function observe(p, method, path, status, action) {
  const [response] = await Promise.all([
    p.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === method),
    action(),
  ]);
  assert.equal(response.status(), status, path);
  return response;
}

async function data(p, path, status=200, body) {
  const session = await (await p.request.get(origin + "/api/auth/session")).json();
  const response = await p.request.fetch(origin + path, {
    method: body ? "POST" : "GET", data:body, headers:{ Origin:origin, "X-JD-Session":session.csrf_token },
  });
  assert.equal(response.status(),status,path);
  return response.json();
}

async function login(p, user) {
  await field(p,"登录名").fill(user);
  await field(p,"密码").fill(password);
  const response = await observe(p,"GET","/api/me/tasks",200,() => button(p,"登录").click());
  await heading(p,"我的任务");
  return response.json();
}

async function create(p,name,drop=false) {
  await link(p,"新建项目").click();
  await field(p,"项目名称").fill(name);
  await field(p,"商品类目").fill("家居收纳");
  await field(p,"主推规格").fill("大号");
  let original, originalKey;
  if (drop) {
    await p.route(origin+"/api/projects",async route => {
      originalKey = route.request().postDataJSON().idempotency_key;
      original = (await (await route.fetch()).json()).project;
      await route.abort();
    },{times:1});
    await button(p,"创建项目").click();
    await p.getByRole("alert").waitFor();
    assert.equal(await field(p,"项目名称").inputValue(),name);
    assert(originalKey);
    assert.equal(original.assignments[0].kind,"project_input");
    await field(p,"项目名称").fill(name + "改");
    await field(p,"项目名称").fill(" " + name + " ");
    await field(p,"商品类目").fill(" 家居收纳");
    await field(p,"主推规格").fill("大号　");
  }
  const saved = await observe(p,"POST","/api/projects",201,() => button(p,"创建项目").click());
  const { project, created } = await saved.json();
  if (drop) {
    assert.equal(saved.request().postDataJSON().idempotency_key,originalKey);
    assert.equal(project.id,original.id);
    assert.deepEqual(project.assignments,original.assignments);
    assert.equal(project.assignments.length,1);
    assert.equal((await data(p,"/api/me/tasks?q="+encodeURIComponent(name))).total,1);
  }
  assert.equal(created,!drop);
  await heading(p,name);
  assert.equal(project.todo_count,1);
  return project.id;
}

async function run(browser) {
  async function page(width=1280) {
    const p = await browser.newPage({viewport:{width,height:900},ignoreHTTPSErrors:true});
    p.setDefaultTimeout(15000);
    p.on("pageerror",e => errors.push(e.message));
    await p.goto(origin);
    return p;
  }
  const owner = await page();
  await field(owner,"初始化码").fill(process.env.JD_SETUP_CODE);
  await field(owner,"店铺名称").fill("新品视觉测试店");
  await field(owner,"登录名").fill("owner");
  await field(owner,"显示名").fill("测试负责人");
  await field(owner,"新密码").fill(password);
  await field(owner,"再次输入新密码").fill(password);
  await button(owner,"创建店铺").click();
  await login(owner,"owner");
  await link(owner,"账号设置").click();

  async function invite(user,display) {
    await field(owner,"登录名").fill(user);
    await field(owner,"显示名").fill(display);
    const invite = await observe(owner,"POST","/api/members",200,() => button(owner,"创建邀请").click());
    const p = await page(375);
    await link(p,"首次使用，接受邀请").click();
    await field(p,"邀请码").fill(invite.request().postDataJSON().token);
    await field(p,"新密码").fill(password);
    await field(p,"再次输入新密码").fill(password);
    await button(p,"激活账号").click();
    await login(p,user);
    return [p,(await invite.json()).member.id];
  }

  const [operator,uid] = await invite("operator","参与运营");
  const [other] = await invite("other","无关运营");
  const mine = await create(operator,"运营草稿",true);
  await capture(operator,"mobile-workspace");
  await link(owner,"我的任务").click();
  const shared = await create(owner,"三色抽纸盒");
  const url = "/api/projects/" + shared;
  await field(owner,"选择运营").selectOption(uid);
  await button(owner,"加入项目").click();
  await button(owner,"移出成员").waitFor();
  await capture(owner,"owner-workspace");
  const visible = await data(operator,"/api/me/tasks");
  assert.deepEqual(visible.counts,{all:2,todo:1,in_progress:1,history:0});
  assert.deepEqual(visible.projects.map(p=>p.id),[mine,shared]);
  assert.equal((await data(owner,"/api/me/tasks")).counts.all,1);
  assert.equal((await data(owner,"/api/projects?view=all")).counts.all,2);
  assert.equal((await data(other,"/api/me/tasks?q=抽纸盒")).counts.all,0);
  await data(other,url,403);
  await data(operator,url+"/approvals",403,{approval_type:"fact_final",target_type:"fact",target_id:randomUUID(),decision:"approved"});
  await link(operator,"我的任务").click();
  await operator.getByText("三色抽纸盒",{exact:true}).waitFor();
  await capture(operator,"mobile-list");
  await field(operator,"搜索项目").fill("三色");
  await button(operator,"搜索").click();
  await operator.getByText("三色抽纸盒",{exact:true}).click();
  await heading(operator,"三色抽纸盒");
  await button(operator,"7 素材交付").click();
  await button(operator,"回到当前阶段").click();
  const version = (await data(operator,url)).project.version;
  for (const target_stage of ["shoot","delivery"]) {
    const blocked = await data(operator,url+"/advance",409,{target_stage,expected_project_version:version,idempotency_key:randomUUID()});
    assert(blocked.blockers.length);
  }
  const second = await page();
  const restored = await login(second,"operator");
  assert.deepEqual(restored.counts,visible.counts);
  await second.getByText("三色抽纸盒",{exact:true}).click();
  await heading(second,"三色抽纸盒");
  await field(second,"主推规格").fill("小号");
  await field(operator,"主推规格").fill("中号");
  await operator.context().setOffline(true);
  await button(operator,"保存修改").click();
  await operator.getByRole("alert").waitFor();
  await operator.context().setOffline(false);
  assert.equal(await field(operator,"主推规格").inputValue(),"中号");
  await observe(operator,"PATCH",url,200,() => button(operator,"保存修改").click());
  await observe(second,"PATCH",url,409,() => button(second,"保存修改").click());
  await button(second,"保留我的修改").waitFor();
  await capture(second,"conflict");
  await button(second,"保留我的修改").click();
  assert.equal((await data(second,url)).project.specification,"中号");
  await observe(second,"PATCH",url,200,() => button(second,"保存修改").click());
  await operator.reload();
  await heading(operator,"三色抽纸盒");
  assert.equal(await field(operator,"主推规格").inputValue(),"小号");
  await require("./products_browser_acceptance.cjs")({
    owner, operator, other, url, field, button, link, observe, data, capture,
  });
  await owner.reload();
  const work = url + "/work-items";
  const submit = await observe(operator,"POST",work,201,()=>button(operator,"提交待办").click());
  const first = (await submit.json()).work_item_id;
  await link(owner,"我的任务").click();
  await owner.getByText("三色抽纸盒",{exact:true}).click();
  await button(owner,"批准复核").waitFor();
  assert(owner.url().includes("work="+first));
  assert.equal(await button(operator,"批准复核").count(),0);
  await capture(owner,"review-before-change");
  await capture(operator,"review-mobile");
  await data(other,work,403);
  await field(operator,"主推规格").fill("新规格");
  await observe(operator,"PATCH",url,200,()=>button(operator,"保存修改").click());
  await observe(owner,"POST",work+"/"+first+"/actions",409,()=>button(owner,"批准复核").click());
  await owner.getByText("主推规格已变更为新规格").waitFor();
  await capture(owner,"review-superseded");
  const reviewer = await page();
  const fresh = await login(reviewer,"owner");
  const next = fresh.projects.find(p=>p.id===shared).work_item_id;
  assert(next && next!==first);
  await reviewer.getByText("三色抽纸盒",{exact:true}).click();
  await field(reviewer,"处理意见").fill("需要补充材质");
  await observe(reviewer,"POST",work+"/"+next+"/actions",200,()=>button(reviewer,"拒绝").click());
  await operator.reload();
  await operator.getByText(/待办历史 ·/).click();
  await operator.getByText(/需要补充材质/).first().waitFor();
  const again = await observe(operator,"POST",work,201,()=>button(operator,"提交待办").click());
  const third = (await again.json()).work_item_id;
  await reviewer.reload();
  await observe(reviewer,"POST",work+"/"+third+"/actions",200,()=>button(reviewer,"批准复核").click());
  await reviewer.getByText(/资料已复核/).first().waitFor();
  assert.equal((await data(reviewer,url+"/authorizations")).authorizations.length,0);
  await capture(reviewer,"review-approved");
  await owner.reload();
  owner.on("dialog",dialog => dialog.accept());
  await observe(owner,"DELETE",url+"/members/"+uid,200,()=>button(owner,"移出成员").click());
  await data(operator,url,403);
  await data(second,url+"/timeline",403);
  assert.equal((await data(operator,"/api/me/tasks")).counts.all,1);
  await owner.reload();
  await observe(owner,"POST",url+"/cancel",200,()=>button(owner,"取消项目").click());
  await link(owner,"我的任务").click();
  await owner.getByRole("button",{name:/历史.*1/}).click();
  await owner.getByText("三色抽纸盒",{exact:true}).click();
  await heading(owner,"三色抽纸盒");
  assert(await field(owner,"项目名称").isEditable() === false);
  assert.equal((await data(owner,"/api/projects")).projects.length,1);
  await data(other,url,403);
  await data(operator,url,403);
  await link(operator,"我的任务").click();
  assert.notEqual(await create(operator,"运营草稿"),mine,"explicit new form allows identical project details");
  assert.equal((await data(operator,"/api/me/tasks")).counts.todo,2);
  assert.deepEqual(errors,[]);
  console.log("Edge",browser.version(),"passed lost create + edit + normalized restore with same key, project and assignment, explicit same-name creation, counts, membership, two sessions, offline edits, conflict resolution, guards, revocation and history.");
}
(async () => {
  const browser = await chromium.launch({executablePath,headless:true});
  try { await run(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
