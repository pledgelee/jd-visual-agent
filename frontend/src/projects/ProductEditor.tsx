import { useEffect, useRef, type ReactNode } from "react";
import { Plus } from "lucide-react";
import type { Accounts } from "../accounts/api";
import type { Detail } from "./ProjectEditor";
import "./products.css";

type SkuFields = { code: string; color: string; specification: string; supplier: string };
type Sku = SkuFields & { id: string; enabled: boolean };
const sources = { supplier: "供应商", measured: "实测", manual: "其他手工记录" };
type Parameter = {
  field_name: string; raw_value: string; normalized_value: string; unit: string;
  source_ref: string; source_type: keyof typeof sources; sku_ids: string[];
};
type Draft = Parameter & { id: string; conflict_sku_ids: string[] };
export type Products = { skus: Sku[]; enabled_sku_count: number; parameter_drafts: Draft[] };
type Impact = { sku_id: string; parameter_draft_ids: string[]; can_disable: boolean };
export type ProductForm =
  | { kind: "sku"; id?: string; fields: SkuFields }
  | { kind: "parameter"; fields: Parameter }
  | { kind: "impact"; impact: Impact }
  | null;

const skuFields = { code: "SKU 编号", color: "颜色", specification: "尺寸 / 规格", supplier: "供应商" };
const keys = Object.keys(skuFields) as (keyof SkuFields)[];

export function rebaseForm(form: ProductForm, before: Detail, current: Detail): ProductForm {
  if (form?.kind === "impact") return null; // Recheck the references at the new version.
  if (form?.kind === "parameter") {
    const active = current.skus.filter(s => s.enabled && form.fields.sku_ids.includes(s.id));
    return { ...form, fields: { ...form.fields, sku_ids: active.map(s => s.id) } };
  }
  if (form?.kind !== "sku" || !form.id) return form;
  const previous = before.skus.find(s => s.id === form.id);
  const updated = current.skus.find(s => s.id === form.id);
  if (!previous || !updated) return null;
  const fields = { ...form.fields };
  for (const key of keys) if (fields[key] === previous[key]) fields[key] = updated[key];
  return { ...form, fields };
}

export function useUnsavedProduct(form: ProductForm) {
  const dirty = form?.kind === "sku" || form?.kind === "parameter";
  useEffect(() => {
    if (!dirty) return;
    function leave(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    const original = location.href;
    let leaving = false;
    function click(event: MouseEvent) {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
      const link = event.target instanceof Element && event.target.closest("a[href^='#']");
      if (link) {
        leaving = confirm("有未保存的商品资料，确认离开？");
        if (!leaving) event.preventDefault();
      }
    }
    function back() {
      if (!leaving && location.hash !== "#/login" && location.href !== original && !confirm("有未保存的商品资料，确认离开？")) {
        history.replaceState(null, "", original);
      }
    }
    window.addEventListener("beforeunload", leave);
    document.addEventListener("click", click, true);
    window.addEventListener("popstate", back);
    return () => {
      window.removeEventListener("beforeunload", leave);
      document.removeEventListener("click", click, true);
      window.removeEventListener("popstate", back);
    };
  }, [dirty]);
}

type Props = {
  api: Accounts; project: Detail; form: ProductForm; disabled: boolean;
  setForm(value: ProductForm): void;
  run(operation: () => Promise<void>): Promise<void>;
  saved(project: Detail): void;
};

export function ProductEditor({ api, project, form, setForm, disabled, run, saved }: Props) {
  const last = useRef<{ payload: string; key: string } | null>(null);
  const url = "/api/projects/" + project.id;
  const editable = project.allowed_actions.includes("project.edit");
  const locked = disabled || !!form;

  function write(path: string, values: object, method: "PATCH" | "POST" = "POST") {
    void run(async () => {
      const payload = JSON.stringify([project.version, path, values]);
      if (last.current?.payload !== payload) last.current = { payload, key: crypto.randomUUID() };
      const result = await api.projectRequest<{ project: Detail }>(url + path,
        { ...values, expected_version: project.version, idempotency_key: last.current.key }, method);
      last.current = null;
      saved(result.project);
    });
  }

  function impact(sku: Sku) {
    void run(async () => {
      const data = await api.projectRequest<Impact>(url + "/skus/" + sku.id + "/impact?expected_version=" + project.version);
      setForm({ kind: "impact", impact: data });
    });
  }

  function controls(s: Sku) {
    const lastEnabled = s.enabled && project.enabled_sku_count === 1;
    return <div className="account-actions">
      <button disabled={locked} onClick={() => setForm({ kind:"sku", id:s.id,
        fields:{ code:s.code, color:s.color, specification:s.specification, supplier:s.supplier } })}>编辑</button>
      <button disabled={locked} onClick={() => impact(s)}>查看影响</button>
      <button disabled={locked || lastEnabled} title={lastEnabled ? "至少保留一个启用的 SKU" : undefined}
        onClick={() => s.enabled ? impact(s) : write("/skus/" + s.id, { enabled:true }, "PATCH")}>
        {s.enabled ? "停用" : "启用"}
      </button>
    </div>;
  }

  const addSku = editable && <button disabled={locked} onClick={() => setForm({ kind:"sku",
    fields:{ code:"", color:"", specification:project.specification, supplier:"" } })}><Plus/>添加 SKU</button>;
  const addParameter = editable && <button disabled={locked || !project.enabled_sku_count}
    onClick={() => setForm({ kind:"parameter", fields:{ field_name:"", raw_value:"", normalized_value:"",
      unit:"", source_type:"supplier", source_ref:"", sku_ids:[] } })}><Plus/>添加参数</button>;
  const cancel = <button type="button" disabled={disabled} onClick={() => setForm(null)}>取消</button>;
  let editor;
  if (form?.kind === "sku") {
    const fields = form.fields;
    editor = <form onSubmit={event => {
      event.preventDefault();
      if (form.id) write("/skus/" + form.id, fields, "PATCH");
      else write("/skus", fields);
    }}>
      <fieldset disabled={disabled} className="account-fields product-fields">
        {keys.map(key => <label key={key}>{skuFields[key]}
          <input value={fields[key]} required={key !== "supplier"} maxLength={["code","color"].includes(key) ? 80 : 200}
            onChange={event => setForm({ ...form, fields:{ ...fields, [key]:event.target.value } })}/>
        </label>)}
        <div className="account-actions"><button className="primary">保存 SKU</button>{cancel}</div>
      </fieldset>
    </form>;
  } else if (form?.kind === "impact") {
    const { sku_id, parameter_draft_ids, can_disable } = form.impact;
    const sku = project.skus.find(s => s.id === sku_id)!;
    editor = <div className="product-impact">
      <h3>{sku.code} · 引用此 SKU 的参数草稿共 {parameter_draft_ids.length} 条</h3>
      {project.parameter_drafts.filter(d => parameter_draft_ids.includes(d.id)).map(d =>
        <p key={d.id}>{d.field_name} · {d.normalized_value} {d.unit} · {sources[d.source_type]} · {d.source_ref}</p>)}
      <p>{sku.enabled && !can_disable ? "至少保留一个启用的 SKU，请先启用其他 SKU。" :
        "停用后保留已有草稿与来源，不能为该 SKU 添加新参数。"}</p>
      <div className="account-actions">
        {can_disable && <button className="danger" disabled={disabled} onClick={() =>
          write("/skus/" + sku_id, { enabled:false, acknowledge_impact:true }, "PATCH")}>确认停用</button>}
        {cancel}
      </div>
    </div>;
  }
  return <ProductTables project={project} controls={editable ? controls : undefined}
    addSku={addSku} addParameter={addParameter} skuEditor={editor}
    parameterEditor={form?.kind === "parameter" &&
      <ParameterForm skus={project.skus} fields={form.fields} disabled={disabled} cancel={cancel}
        change={fields => setForm({ kind:"parameter", fields })} save={() => write("/parameter-drafts", form.fields)} />}/>;
}

function ParameterForm({ skus, fields, disabled, cancel, change, save }: {
  skus: Sku[]; fields: Parameter; disabled: boolean; cancel: ReactNode;
  change(fields: Parameter): void; save(): void;
}) {
  const input = (key: keyof Omit<Parameter, "source_type" | "sku_ids">, length: number, list?: string) =>
    <input required maxLength={length} value={fields[key]} list={list}
      onChange={event => change({ ...fields, [key]:event.target.value })}/>;
  return <form onSubmit={event => { event.preventDefault(); save(); }}>
    <fieldset className="account-fields product-fields" disabled={disabled}>
      <label>参数名{input("field_name",80)}</label>
      <label>原文{input("raw_value",1000)}</label>
      <label>规范值{input("normalized_value",200)}</label>
      <label>单位{input("unit",32,"units")}</label>
      <datalist id="units">{["mm","cm","m","g","kg","个","无量纲"].map(u => <option value={u} key={u}/>)}</datalist>
      <label>来源类型<select aria-label="来源类型" value={fields.source_type} onChange={event =>
        change({ ...fields, source_type:event.target.value as Parameter["source_type"] })}>
        {Object.entries(sources).map(([key,title]) => <option key={key} value={key}>{title}</option>)}
      </select></label>
      <label className="source-ref">来源引用{input("source_ref",500)}</label>
      <fieldset className="sku-options">
        <legend>适用 SKU（至少一项）</legend>
        {skus.filter(s => s.enabled).map(s => <label key={s.id}>
          <input type="checkbox" checked={fields.sku_ids.includes(s.id)}
            onChange={event => change({ ...fields, sku_ids:event.target.checked ?
              [...fields.sku_ids,s.id] : fields.sku_ids.filter(id => id !== s.id) })}/>
          {s.code} · {s.color} · {s.specification}
        </label>)}
      </fieldset>
      <div className="account-actions">
        <button className="primary" disabled={!fields.sku_ids.length}>保存参数草稿</button>{cancel}
      </div>
    </fieldset>
  </form>;
}

export function ProductTables({ project, controls, addSku, addParameter, skuEditor, parameterEditor }: {
  project: Products; controls?(s: Sku): ReactNode; addSku?: ReactNode; addParameter?: ReactNode;
  skuEditor?: ReactNode; parameterEditor?: ReactNode;
}) {
  const rows = project.skus.flatMap(sku => project.parameter_drafts
    .filter(d => d.sku_ids.includes(sku.id))
    .sort((a,b) => a.field_name.localeCompare(b.field_name, "zh"))
    .map(draft => ({ sku, draft })));
  return <div className="product-ledger account-stack">
    <section className="account-panel">
      <div className="project-title"><h3>SKU 台账 · 已启用 {project.enabled_sku_count} / {project.skus.length}</h3>{addSku}</div>
      {project.skus.length ? <table className="account-table" aria-label="SKU 台账">
        <thead><tr><th>SKU 编号</th><th>颜色</th><th>尺寸 / 规格</th><th>供应商</th><th>状态</th>{controls && <th>操作</th>}</tr></thead>
        <tbody>{project.skus.map(s => <tr key={s.id}>
          <td data-field="SKU 编号"><strong>{s.code}</strong></td><td data-field="颜色">{s.color}</td>
          <td data-field="尺寸 / 规格">{s.specification}</td><td data-field="供应商">{s.supplier || "未填"}</td>
          <td data-field="状态"><span className={s.enabled ? "account-tag" : "account-muted"}>{s.enabled ? "启用中" : "已停用"}</span></td>
          {controls && <td>{controls(s)}</td>}
        </tr>)}</tbody>
      </table> : <p className="account-muted">每种颜色或尺寸单独录入一个 SKU，可先保存项目，稍后补充。</p>}
      {skuEditor}
    </section>
    <section className="account-panel">
      <div className="project-title"><h3>参数草稿 · {project.parameter_drafts.length} 条</h3>{addParameter}</div>
      {rows.length ? <table className="account-table" aria-label="参数草稿">
        <thead><tr><th>适用 SKU</th><th>参数名</th><th>原文</th><th>规范值</th><th>来源</th><th>状态</th></tr></thead>
        <tbody>{rows.map(({sku, draft:d}) => <tr key={sku.id+d.id}>
          <td data-field="适用 SKU">{sku.code}{!sku.enabled && "（已停用）"}</td>
          <td data-field="参数名">{d.field_name}</td><td data-field="原文" className="raw-value">{d.raw_value}</td>
          <td data-field="规范值">{d.normalized_value} {d.unit}</td>
          <td data-field="来源"><div><small>{sources[d.source_type]}</small><div>{d.source_ref}</div></div></td>
          <td data-field="状态">{d.conflict_sku_ids.includes(sku.id) ? <strong className="conflict">异值待裁决</strong> : "草稿"}</td>
        </tr>)}</tbody>
      </table> : <p className="account-muted">选择启用的 SKU，逐条填写参数及来源。不同来源的值分别保留。</p>}
      {parameterEditor}
    </section>
  </div>;
}
