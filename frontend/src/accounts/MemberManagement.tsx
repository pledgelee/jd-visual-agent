import { useId, useState } from "react";
import { accountError, type AccountError, type Accounts, type Assignment, type IssuedToken, type Member, type Session } from "./api";
import { ActionForm, ErrorMessage, IdentityFields, Panel, PasswordField, value } from "./components";

type Change = { id: string; kind: "disable"; assignments: Assignment[] } |
  { id: string; kind: "enable" | "transfer" };

const statuses = { active: "启用", disabled: "已停用", invited: "待激活" };

export function MemberManagement({ api, members, identity, updateMember, refreshIdentity, busy, run }: {
  api: Accounts;
  members: Member[] | null;
  identity: Session;
  updateMember(member: Member): void;
  refreshIdentity(): Promise<void>;
  busy: boolean;
  run(action: () => Promise<void>): Promise<void>;
}) {
  const [issued, setIssued] = useState<(IssuedToken & { reset: boolean }) | null>(null);
  const [change, setChange] = useState<Change | null>(null);
  const [error, setError] = useState<AccountError | null>(null);
  const [notice, setNotice] = useState("");
  const targetLabel = useId();
  const selected = change && members?.find((member) => member.id === change.id && member.role === "operator");
  const targets = members?.filter((member) => member.id !== selected?.id && member.status === "active") ?? [];
  const pendingTarget = identity.pending_transfer?.target_id;

  function click(action: () => Promise<void>) {
    setError(null);
    setNotice("");
    setIssued(null);
    void run(action).catch((failure) => setError(accountError(failure)));
  }

  function showIssued(result: IssuedToken, reset: boolean) {
    updateMember(result.member);
    setIssued({ ...result, reset });
  }

  async function loadImpact(member: Member) {
    const { assignments } = await api.memberImpact(member.id);
    setChange({ id: member.id, kind: "disable", assignments });
  }

  return (
    <>
      <Panel title="新增运营成员">
        <ActionForm label="创建邀请" disabled={busy} submit={(data) => run(async () => {
          setIssued(null);
          setNotice("");
          showIssued(await api.addMember(value(data, "username").trim(), value(data, "display_name").trim()), false);
        })}>
          <IdentityFields />
        </ActionForm>
      </Panel>
      <Panel title="成员管理" description="停用前须转交未完成的待办，历史记录仍会保留。">
        <div className="account-stack">
          <ErrorMessage error={error} />
          {notice && <p className="account-feedback" role="status">{notice}</p>}
          {issued && (
            <div className="account-feedback" role="status">
              {issued.member.display_name}的一次性{issued.reset ? "密码重置码" : "邀请码"}。请通过受控方式交给成员。
              <code className="account-token">{issued.token}</code>
              <button type="button" disabled={busy} onClick={() => setIssued(null)}>关闭凭证</button>
            </div>
          )}
          {members === null ? <p className="account-muted">正在读取成员信息…</p> : (
            <div className="account-table-wrap">
              <table className="account-table">
                <thead><tr><th>成员</th><th>角色</th><th>状态</th><th>操作</th></tr></thead>
                <tbody>{members.map((member) => (
                  <tr key={member.id}>
                    <td className="account-member-name">{member.display_name}<small>{member.username}</small></td>
                    <td>{member.role === "owner" ? "负责人" : "运营"}</td>
                    <td><span className="account-tag">{statuses[member.status]}</span></td>
                    <td>
                      {member.role === "operator" && (
                        <div className="account-actions">
                          {member.status === "invited" && <>
                            <button type="button" disabled={busy} onClick={() => click(async () => {
                              showIssued(await api.issueMemberToken(member, false), false);
                            })}>重新发放邀请</button>
                            <button type="button" disabled={busy} onClick={() => click(async () => {
                              updateMember(await api.revokeMemberToken(member, false));
                              setNotice(`${member.display_name}的邀请码已撤销。`);
                            })}>撤销邀请码</button>
                          </>}
                          {member.status === "active" && <>
                            <button type="button" disabled={busy} onClick={() => click(async () => {
                              showIssued(await api.issueMemberToken(member, true), true);
                            })}>发放重置码</button>
                            <button type="button" disabled={busy} onClick={() => click(async () => {
                              updateMember(await api.revokeMemberToken(member, true));
                              setNotice(`${member.display_name}的重置码已撤销。`);
                            })}>撤销重置码</button>
                            <button type="button" className="danger" disabled={busy} onClick={() => click(() => loadImpact(member))}>停用</button>
                            <button type="button" disabled={busy || Boolean(pendingTarget)}
                              onClick={() => setChange({ id: member.id, kind: "transfer" })}>发起移交</button>
                          </>}
                          {member.status === "disabled" && (
                            <button type="button" disabled={busy} onClick={() => setChange({ id: member.id, kind: "enable" })}>重新启用</button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          )}
        </div>
      </Panel>
      {selected && change && (
        <Panel title={change.kind === "transfer" ? `移交给 ${selected.display_name}` :
          change.kind === "enable" ? `重新启用 ${selected.display_name}` : `停用 ${selected.display_name}`}>
          {change.kind === "disable" && selected.id === pendingTarget ? (
            <p>该成员正在等待确认负责人移交。请先在“负责人移交”中取消请求。</p>
          ) : change.kind === "disable" && change.assignments.length ? (
            <div className="account-stack">
              <p>先转交以下未完成的待办。</p>
              <ul>{change.assignments.map((assignment) => <li key={assignment.id}>{assignment.kind} · {assignment.id}</li>)}</ul>
              {targets.length ? (
                <ActionForm key={selected.id + "-reassign"} label="转交待办" disabled={busy} back={() => setChange(null)}
                  submit={(data) => run(async () => {
                    await api.reauthenticate(value(data, "current_password"));
                    updateMember(await api.reassignMember(selected, value(data, "target_id")));
                    await loadImpact(selected);
                  })}>
                  <label>
                    <span id={targetLabel}>待办接收人</span>
                    <select name="target_id" aria-labelledby={targetLabel} required defaultValue="">
                      <option value="" disabled>选择已启用成员</option>
                      {targets.map((target) => <option key={target.id} value={target.id}>{target.display_name}</option>)}
                    </select>
                  </label>
                  <PasswordField />
                </ActionForm>
              ) : <p>请先在成员管理中邀请或启用一名接收人，再转交待办。</p>}
            </div>
          ) : (
            <ActionForm key={selected.id + "-" + change.kind} disabled={busy} back={() => setChange(null)}
              label={change.kind === "transfer" ? "确认发起移交" : change.kind === "enable" ? "确认启用" : "确认停用"}
              submit={(data) => run(async () => {
                await api.reauthenticate(value(data, "current_password"));
                if (change.kind === "transfer") {
                  await api.transferOwner(selected);
                  setChange(null);
                  await refreshIdentity();
                } else if (change.kind === "enable") {
                  updateMember(await api.enableMember(selected));
                  setChange(null);
                } else {
                  try {
                    updateMember(await api.disableMember(selected));
                    setChange(null);
                  } catch (failure) {
                    if (accountError(failure).code === "assignments_require_transfer") {
                      await loadImpact(selected);
                      return;
                    }
                    throw failure;
                  }
                }
              })}>
              {change.kind === "disable" && <p>停用后该成员的现有会话将失效。</p>}
              <PasswordField />
            </ActionForm>
          )}
        </Panel>
      )}
    </>
  );
}
