import { useEffect, useRef, useState } from "react";
import { CircleAlert, Save, UserMinus, UserPlus } from "lucide-react";
import { accountError, type AccountError, type Accounts, type Member } from "../accounts/api";
import { displayDate, ErrorMessage } from "../accounts/components";
import { stages, type Project } from "./ProjectWorkspace";
import { ProductEditor, ProductTables, rebaseForm, useUnsavedProduct, type ProductForm, type Products } from "./ProductEditor";
import { ProjectJobHistory } from "./ProjectJobHistory";
import { WorkPanel, type WorkItem } from "./WorkPanel";

export type Detail = Project & Products & {
  members: Pick<Member,"display_name"|"id"|"role"|"status">[];
  assignments: {id:string; kind:string; assignee:string}[];
  timeline: {id:string; version:number; stage:string; action:string; created_at:string}[];
  work_items: WorkItem[];
};
const labels: Record<string,string> = { name:"项目名称", category:"商品类目", specification:"主推规格",
  skus:"SKU 台账", parameter_drafts:"参数草稿",
  members:"成员", status:"项目状态", assignee:"处理人", owner_id:"负责人", archived_at:"归档时间" };
const actions: Record<string,string> = {
  sku_created:"添加 SKU", sku_edited:"更新 SKU", parameter_added:"添加参数草稿",
  imported:"导入原项目", created:"创建项目", edited:"修改项目资料", cancelled:"取消项目", reassigned:"转交任务",
  owner_changed:"变更负责人", project_member_added:"加入成员", project_member_removed:"移出成员", project_member_restored:"恢复成员",
};
const fields = ["name","category","specification"] as const;
const blank = { name:"", category:"", specification:"" };
const values = (p: Detail) => ({ name:p.name, category:p.category, specification:p.specification });

export function ProjectEditor({ api, id, members, suffix, focus }: {
  api: Accounts; id: string; members: Member[] | null; suffix: string; focus?: string | null;
}) {
  const [project, setProject] = useState<Detail>();
  const [draft, setDraft] = useState(blank);
  const [form, setForm] = useState<ProductForm>(null);
  useUnsavedProduct(form);
  const creationKeys = useRef(new Map<string, string>());
  const [step, setStep] = useState("input");
  const [error, setError] = useState<AccountError|null>(null);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);
  const url = "/api/projects/" + id;
  const creating = id === "new";
  const conflict = error?.code === "version_conflict" ? error.current as Detail : undefined;
  const manage = project?.allowed_actions.includes("project.manage");
  const dirty = project && fields.some(k => project[k] !== draft[k]);
  const pending = busy || dirty || !!conflict || !!form;

  function read(p: Detail) {
    setProject(p);
    setDraft(values(p));
    setForm(null);
    setStep(p.stage);
    setError(null);
  }

  useEffect(() => {
    if (creating) return;
    let active = true;
    api.projectRequest<{project:Detail}>(url)
      .then(result => { if (active) read(result.project); })
      .catch(e => { if (active) setError(accountError(e)); });
    return () => { active = false; };
  }, [api, creating, url, retry]);

  async function run(operation: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setNotice("");
    setError(null);
    try {
      await operation();
    } catch (failure) {
      const err = accountError(failure);
      setError(err);
      if (err.code === "http_403" || err.code === "project_access_denied") {
        setForm(null);
        setProject(undefined);
      }
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (creating) {
      const input = { name:draft.name.trim(), category:draft.category.trim(), specification:draft.specification.trim() };
      const signature = JSON.stringify(input);
      const key = creationKeys.current.get(signature) ?? crypto.randomUUID();
      creationKeys.current.set(signature, key);
      const { project: saved } = await api.projectRequest<{project:Detail}>("/api/projects", { ...input, idempotency_key:key });
      location.hash = "#/projects/" + saved.id + suffix;
    } else {
      const { project: saved } = await api.projectRequest<{project:Detail}>(url, { ...draft, expected_version:project!.version }, "PATCH");
      read(saved);
      setNotice("项目资料已保存");
    }
  }

  async function changeMember(uid: string, remove=false) {
    if (remove) await api.projectRequest(url + "/members/" + uid + "?expected_version=" + project!.version, {}, "DELETE");
    else await api.projectRequest(url + "/members", { user_id:uid, expected_version:project!.version });
    read((await api.projectRequest<{project:Detail}>(url)).project);
  }

  if (!creating && !project) return error ? <>
    <ErrorMessage error={error} />
    <button onClick={() => { setError(null); setRetry(n=>n+1); }}>重新加载</button>
  </> : <p role="status">正在读取项目…</p>;

  const editing = creating || project?.allowed_actions.includes("project.edit");
  return <div className="account-stack">
    <div className="project-title">
      <h2>{project?.name || "新建项目"}</h2>
      {project && <small>负责人 {project.owner_name} · 版本 {project.version}</small>}
    </div>
    {project && <>
      <nav className="project-steps" aria-label="七步工作区">
        {Object.entries(stages).map(([k,label],i) =>
          <button key={k} aria-current={step===k ? "page" : undefined} onClick={() => {
            if (form && form.kind !== "impact" && step !== k && !confirm("有未保存的商品资料，确认放弃并切换步骤？")) return;
            if (step !== k) setForm(null);
            setStep(k);
          }}>{i+1} {label}</button>)}
      </nav>
      <p className="step-status">
        {project.archived_at ? (project.status === "cancelled" ? "已取消" : "已归档") : "当前阶段"} · {stages[project.stage]}
        {project.stage !== step && "　正在查看 · " + stages[step]}
      </p>
      {project.blockers.map(b => <p className="project-blocker" key={b.reason}><CircleAlert/>{b.reason}</p>)}
      {project.stage !== step && <button onClick={() => setStep(project.stage)}>回到当前阶段</button>}
    </>}
    <ErrorMessage error={error} />
    {notice && <p className="account-feedback" role="status">{notice}</p>}
    {conflict && <div className="account-stack">
      <h3>服务器版本 {conflict.version} · 变更了{Object.keys(error?.differences || {}).map(k => labels[k] || k).join("、")}</h3>
      {!!(error?.differences?.skus || error?.differences?.parameter_drafts) &&
        <ProductTables project={conflict} />}
      <table className="account-table"><thead><tr><th>字段</th><th>本次输入</th><th>服务器</th></tr></thead>
        <tbody>{fields.map(k => <tr key={k}><td>{labels[k]}</td><td>{draft[k] || "空"}</td><td>{conflict[k] || "空"}</td></tr>)}</tbody>
      </table>
      <div className="account-actions">
        <button onClick={() => read(conflict)}>采用服务器版本</button>
        {!conflict.archived_at && <button onClick={() => {
          const merged = values(conflict);
          for (const k of fields) if (project![k] !== draft[k]) merged[k] = draft[k];
          const next = rebaseForm(form, project!, conflict);
          read(conflict);
          setForm(next);
          setDraft(merged);
          if (form?.kind === "parameter" && next?.kind === "parameter" &&
              next.fields.sku_ids.length !== form.fields.sku_ids.length) {
            setNotice("部分 SKU 已停用，请重新核对适用范围后保存");
          } else {
            setNotice(form?.kind === "impact" ? "项目已更新，请重新查看停用影响" : "已保留本次修改，请核对后保存");
          }
        }}>保留我的修改</button>}
      </div>
    </div>}
    {(step === "input" || creating) && <form onSubmit={event => { event.preventDefault(); void run(save); }}>
      <fieldset className="account-fields project-fields" disabled={busy || !!conflict || !!form}>
        {fields.map(k => <label key={k}>{labels[k]}
          <input value={draft[k]} readOnly={!editing} required={k === "name"} maxLength={k === "category" ? 120 : 200}
            onChange={event => {
              setDraft({ ...draft, [k]:event.target.value });
              setNotice("");
            }} />
        </label>)}
        {editing && <button className="primary" disabled={!draft.name.trim() || (!creating && !dirty)}>
          <Save/>{creating ? "创建项目" : "保存修改"}</button>}
      </fieldset>
    </form>}
    {project && <>
      {project.archived_at && <ProjectJobHistory api={api} projectId={project.id} onDenied={failure => {
        const denied = accountError(failure);
        setError(denied);
        if (denied.code === "http_403" || denied.code === "project_access_denied") {
          setProject(undefined);
        }
      }} />}
      {step === "input" && <ProductEditor api={api} project={project} form={form}
        setForm={next => { setForm(next); setError(null); setNotice(""); }}
        disabled={busy || !!dirty || !!conflict} run={run}
        saved={p => { read(p); setNotice("商品资料已保存"); }} />}
      <WorkPanel project={project} focus={focus ?? null} disabled={busy || !!dirty || !!conflict}
        error={error} send={(path, payload) => run(async () => {
          await api.projectRequest(url + "/work-items" + path, payload);
          read((await api.projectRequest<{project:Detail}>(url)).project);
        })} />
      <div className="account-columns project-secondary">
        <div>
          <h3>未决任务 · {project.pending_count}</h3>
          {project.assignments.map(a => <p key={a.id}>{a.kind === "project_input" ? "完善商品资料" : a.kind} · {a.assignee}</p>)}
          <h3>项目成员</h3>
          <ul className="account-list">{project.members.map(m => <li key={m.id}>
            {m.display_name}
            {(manage || project.allowed_actions.includes("project.remove_member")) && m.role === "operator" && <button className="danger" disabled={pending}
              onClick={() => { if (confirm("移出成员后，其未决任务将转交给负责人。")) void run(() => changeMember(m.id,true)); }}>
              <UserMinus/>移出成员</button>}
          </li>)}</ul>
          {manage && members && <form className="account-actions" onSubmit={event => {
            event.preventDefault();
            const uid = String(new FormData(event.currentTarget).get("member"));
            void run(() => changeMember(uid));
          }}>
            <select aria-label="选择运营" name="member" required defaultValue="">
              <option value="">选择运营</option>
              {members.filter(m => m.role === "operator" && m.status === "active" && !project.members.some(p => p.id === m.id))
                .map(m => <option key={m.id} value={m.id}>{m.display_name} · {m.username}</option>)}
            </select>
            <button disabled={pending}><UserPlus/>加入项目</button>
          </form>}
        </div>
        <div>
          <div className="project-title"><h3>项目时间线</h3><a href={"#/projects/"+id+"/timeline"}>查看操作记录</a></div>
          <ul className="account-list">{project.timeline.map(e => <li key={e.id}>
            <span>v{e.version} · {actions[e.action] || e.action}</span><small>{displayDate(e.created_at)}</small>
          </li>)}</ul>
        </div>
      </div>
      {manage && <button className="danger" disabled={pending} onClick={() => {
        if (confirm("确认取消项目并归入历史？")) void run(async () => {
          read((await api.projectRequest<{project:Detail}>(url + "/cancel", { expected_version:project.version })).project);
        });
      }}>取消项目</button>}
    </>}
  </div>;
}
