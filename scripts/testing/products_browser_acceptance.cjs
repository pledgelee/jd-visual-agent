const assert = require("node:assert/strict");

module.exports = async function products({owner, operator, other, url, field, button, link, observe, data, capture}) {
  const path = url + "/skus";
  const drafts = url + "/parameter-drafts";
  const row = (p, code) => p.getByRole("row").filter({hasText:code});
  const read = async () => (await data(operator, url)).project;
  assert.equal((await read()).enabled_sku_count, 0);
  await operator.getByText("请先添加至少一个启用的 SKU").waitFor();
  await button(operator,"添加 SKU").click();
  await field(operator,"SKU 编号").fill("SKU-A");
  await button(operator,"保存 SKU").click();
  assert.equal(await field(operator,"颜色").evaluate(input => input.validity.valueMissing),true);
  const prompt = operator.waitForEvent("dialog");
  operator.once("dialog", dialog => dialog.dismiss());
  await link(operator,"我的任务").click();
  assert.match((await prompt).message(),/未保存/);
  assert(operator.url().includes("#/projects/"));
  assert.equal(await field(operator,"SKU 编号").inputValue(),"SKU-A");
  operator.once("dialog", dialog => dialog.dismiss());
  await button(operator,"2 补拍指导").click();
  assert.equal(await field(operator,"SKU 编号").inputValue(),"SKU-A");
  await field(operator,"颜色").fill("白");
  await field(operator,"供应商").fill("合成样品厂");
  const save = button(operator,"保存 SKU");
  await operator.context().setOffline(true);
  await save.click();
  await operator.getByRole("alert").waitFor();
  await operator.context().setOffline(false);
  assert.equal(await field(operator,"SKU 编号").inputValue(),"SKU-A");
  await observe(operator,"POST",path,201,()=>save.click());
  await button(row(operator,"SKU-A"),"编辑").waitFor();
  await operator.getByText(/待接入适用的补拍检查模板/).waitFor();
  assert(await button(row(operator,"SKU-A"),"停用").isDisabled());
  await owner.reload();
  await button(row(owner,"SKU-A"),"编辑").click();
  await field(owner,"颜色").fill("米白");
  for (const [code,color] of [["SKU-B","绿"],["SKU-C","蓝"]]) {
    await button(operator,"添加 SKU").click();
    await field(operator,"SKU 编号").fill("SKU-A");
    await field(operator,"颜色").fill(color);
    if (code === "SKU-B") {
      await observe(operator,"POST",path,409,()=>save.click());
      await operator.getByText(/相同的 SKU 编号/).waitFor();
    }
    await field(operator,"SKU 编号").fill(code);
    await observe(operator,"POST",path,201,()=>save.click());
    await row(operator,code).waitFor();
  }
  const item = path + "/" + (await read()).skus[0].id;
  await observe(owner,"PATCH",item,409,()=>button(owner,"保存 SKU").click());
  await button(owner,"保留我的修改").waitFor();
  await capture(owner,"sku-conflict");
  await button(owner,"保留我的修改").click();
  assert.equal(await field(owner,"颜色").inputValue(),"米白");
  await observe(owner,"PATCH",item,200,()=>button(owner,"保存 SKU").click());
  await operator.reload();
  await row(operator,"SKU-A").getByText("米白",{exact:true}).waitFor();
  await operator.emulateMedia({colorScheme:"dark"});
  for (const [source,raw,value,ref] of [["supplier","约 12 厘米","120","供应商表 1"],["measured","11.9 厘米","119","测量单 2"]]) {
    await button(operator,"添加参数").click();
    await field(operator,"参数名").fill("长度");
    await field(operator,"原文").fill(raw);
    await field(operator,"规范值").fill(value);
    await operator.getByRole("combobox",{ name:"来源类型", exact:true }).selectOption(source);
    await field(operator,"来源引用").fill(ref);
    await operator.getByRole("checkbox",{name:/SKU-A/}).check();
    await button(operator,"保存参数草稿").click();
    assert.equal(await field(operator,"单位").evaluate(input => input.validity.valueMissing),true);
    await field(operator,"单位").fill("mm");
    if (source === "supplier") {
      await operator.route("**" + drafts, async route => {
        assert.equal((await route.fetch()).status(),201);
        await route.abort();
      }, {times:1});
      await button(operator,"保存参数草稿").click();
      await operator.getByRole("alert").waitFor();
      assert.equal(await field(operator,"来源引用").inputValue(),ref);
    }
    const response = await observe(operator,"POST",drafts,201,()=>button(operator,"保存参数草稿").click());
    assert.equal((await response.json()).replayed,source === "supplier");
    await operator.getByText(ref,{exact:true}).waitFor();
  }
  await operator.reload();
  await operator.getByText("供应商表 1",{exact:true}).waitFor();
  await operator.getByText("测量单 2",{exact:true}).waitFor();
  await operator.getByText(/待裁决/).first().waitFor();
  assert.equal(await operator.evaluate(()=>innerWidth),375);
  await capture(operator,"sku-mobile");
  await observe(operator,"GET",item+"/impact",200,()=>button(row(operator,"SKU-A"),"查看影响").click());
  await button(operator,"取消").click();
  assert.equal((await read()).enabled_sku_count,3);
  await observe(operator,"GET",item+"/impact",200,()=>button(row(operator,"SKU-A"),"停用").click());
  await operator.getByText(/引用此 SKU 的参数草稿共 2 条/).waitFor();
  await observe(operator,"PATCH",item,200,()=>button(operator,"确认停用").click());
  await button(row(operator,"SKU-A"),"启用").waitFor();
  const project = await read();
  assert.equal(project.enabled_sku_count,2);
  assert.equal(project.parameter_drafts.length,2);
  await data(other,item+"/impact?expected_version="+project.version,403);
  await observe(operator,"PATCH",item,200,()=>button(row(operator,"SKU-A"),"启用").click());
  assert.equal((await read()).enabled_sku_count,3);
  await owner.reload();
  await owner.getByText("测量单 2",{exact:true}).waitFor();
  await capture(owner,"sku-desktop");
  console.log("T-06 passed three SKUs, duplicate, offline retry, navigation, conflict, parameter sources, impact and toggles.");
};
