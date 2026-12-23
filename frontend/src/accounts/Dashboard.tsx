import { useEffect, useState } from "react";
import { AccountError, type Accounts, type AccountSession, type Member, type Session } from "./api";
import { ActionForm, confirmedPassword, ErrorMessage, IdentityFields, NewPasswordFields, Panel, TextField, value } from "./components";

export function Dashboard({ api, identity, onLogout }: { api: Accounts; identity: Session; onLogout(): Promise<void> }) {
  const [members, setMembers] = useState<Member[]>([]);
  const [sessions, setSessions] = useState<AccountSession[]>([]);
  const [memberError, setMemberError] = useState<AccountError | null>(null);
  const [notice, setNotice] = useState("");
  const isOwner = identity.user.role === "owner";
  const [membersLoading, setMembersLoading] = useState(isOwner);
  const pendingTransferId = transferId(identity.pending_transfer);

  useEffect(() => {
    if (isOwner) {
      api.members().then(setMembers).catch((error: unknown) => setMemberError(
        error instanceof AccountError ? error : new AccountError("成员列表加载失败。"),
      )).finally(() => setMembersLoading(false));
    }
    api.sessions().then(setSessions).catch(() => setSessions([]));
  }, [api, isOwner]);

  async function addMember(data: FormData) {
    const result = await api.addMember(value(data, "username").trim(), value(data, "display_name").trim());
    setMembers((current) => [...current, result.member]);
    setNotice(result.invitation_token
      ? "成员已创建。一次性邀请码通过受控方式交给成员。页面刷新后无法再次查看。"
      : "成员已创建。");
  }

  async function transfer(member: Member): Promise<void> {
    await api.transferOwner(member.id);
    setNotice("负责人移交已发起，等待目标成员确认。");
  }

  async function createMemberToken(member: Member, reset: boolean): Promise<void> {
    const result = await api.issueMemberToken(member.id, reset);
    setNotice((reset ? "一次性密码重置码" : "一次性邀请码") + "仅显示一次：" + result.one_time_token);
  }

  async function disableMember(member: Member): Promise<void> {
    const impact = await api.memberImpact(member.id);
    const promptText = impact.assignments.length
      ? "该成员还有 " + impact.assignments.length + " 项待办。请先在负责的项目中完成转交，再停用账号。"
      : "确认停用 " + member.display_name + " 吗？停用后其现有会话将失效。";
    if (impact.assignments.length) throw new AccountError(promptText, "assignments_require_transfer",
      undefined, impact.assignments.map((assignment) => assignment.kind + " · " + assignment.id));
    if (window.confirm(promptText)) await api.disableMember(member.id);
  }

  return (
    <>
      <header className="account-topbar">
        <div className="account-topbar-content">
          <span className="account-brand">京东新品视觉智能体</span>
          <div className="account-identity">
            <span>{identity.user.display_name} · {isOwner ? "负责人" : "运营"}</span>
            <button type="button" onClick={onLogout}>退出</button>
          </div>
        </div>
      </header>
      <main className="workspace account-stack">
        <header className="account-header">
          <h1>{identity.store?.name ?? "店铺工作区"}</h1>
          <p className="account-muted">账号与访问管理</p>
        </header>
        {notice && <p className="account-feedback" role="status">{notice}</p>}
        {pendingTransferId && <Panel title="负责人移交">
          <p>你有一项待确认的负责人移交请求。</p>
          <button type="button" className="primary" onClick={async () => {
            await api.acceptTransfer(pendingTransferId);
            await onLogout();
          }}>确认移交并重新登录</button>
        </Panel>}
        <div className="account-columns">
          <Panel title="登录会话" description="只显示当前有效会话，可退出不再使用的设备。">
            {sessions.length === 0 ? <p className="account-muted">当前会话信息暂不可用。</p> :
              <ul className="account-list">{sessions.map((item) => <li key={item.id}>
                <p>{item.current ? "本次登录" : "其他会话"}<small>{new Date(item.last_seen_at).toLocaleString()}</small></p>
                {!item.current && <button type="button" className="danger" onClick={async () => {
                  await api.revokeSession(item.id);
                  setSessions(await api.sessions());
                }}>退出会话</button>}
              </li>)}</ul>}
          </Panel>
          <Panel title="个人设置" description="修改密码后，其他会话会被撤销。">
            <ActionForm label="修改密码" submit={async (data) => {
              await api.changePassword(value(data, "current_password"), confirmedPassword(data));
              setNotice("密码已更新，其他会话已退出。");
            }}>
              <TextField label="当前密码" name="current_password" type="password" autoComplete="current-password" />
              <NewPasswordFields />
            </ActionForm>
          </Panel>
          {isOwner ? (
            <Panel title="新增运营成员" description="邀请凭证只展示一次，成员自行设置密码。">
              <ActionForm label="创建邀请" submit={addMember}>
                <IdentityFields />
              </ActionForm>
            </Panel>
          ) : (
            <Panel title="工作区权限" description="运营仅可访问参与的项目，店铺全量数据由负责人管理。">
              <p>你当前以运营身份登录。需要项目访问或账号帮助时，请联系负责人。</p>
            </Panel>
          )}
        </div>
        {isOwner && (
          <Panel title="成员管理" description="停用前应先完成待办转交，历史记录仍会保留。">
            <ErrorMessage error={memberError} />
            {membersLoading ? <p className="account-muted">正在读取成员信息…</p> : members.length === 0 ? <p className="account-muted">暂无运营成员。</p> : (
              <div className="account-table-wrap">
                <table className="account-table">
                  <thead><tr><th>成员</th><th>状态</th><th>待办</th><th>操作</th></tr></thead>
                  <tbody>{members.map((member) => <MemberRow key={member.id} api={api} member={member}
                    onDisable={disableMember}
                    onTransfer={() => transfer(member)}
                    onIssue={(reset) => createMemberToken(member, reset)}
                    onChanged={async () => setMembers(await api.members())} />)}</tbody>
                </table>
              </div>
            )}
          </Panel>
        )}
      </main>
    </>
  );
}

function transferId(value: unknown): string | null {
  if (!value || typeof value !== "object") return null;
  const id = (value as { id?: unknown }).id;
  return typeof id === "string" && id ? id : null;
}

function MemberRow({ api, member, onDisable, onTransfer, onIssue, onChanged }: {
  api: Accounts;
  member: Member;
  onDisable(member: Member): Promise<void>;
  onTransfer(): Promise<void>;
  onIssue(reset: boolean): Promise<void>;
  onChanged(): Promise<void>;
}) {
  const [error, setError] = useState<AccountError | null>(null);
  async function disable() {
    setError(null);
    try { await onDisable(member); await onChanged(); }
    catch (failure) { setError(failure instanceof AccountError ? failure : new AccountError("停用失败。")); }
  }
  return (
    <tr>
      <td className="account-member-name">{member.display_name}<small>{member.username}</small></td>
      <td><span className="account-tag">{member.status === "active" ? "启用" : member.status === "disabled" ? "已停用" : "待激活"}</span></td>
      <td>{member.pending_tasks ?? "待查询"}</td>
      <td>
        {member.status === "active" && <>
          <button type="button" onClick={async () => {
            setError(null);
            try { await onIssue(true); } catch (failure) {
              setError(failure instanceof AccountError ? failure : new AccountError("密码重置码发放失败。"));
            }
          }}>重置密码</button>
          <button type="button" className="danger" onClick={disable}>停用</button>
          <button type="button" onClick={async () => {
            setError(null);
            try { await onTransfer(); } catch (failure) {
              setError(failure instanceof AccountError ? failure : new AccountError("移交失败。"));
            }
          }}>发起移交</button>
        </>}
        {member.status === "invited" && <button type="button" onClick={async () => {
          setError(null);
          try { await onIssue(false); } catch (failure) {
            setError(failure instanceof AccountError ? failure : new AccountError("邀请重新发放失败。"));
          }
        }}>重新发放邀请</button>}
        {error && <ErrorMessage error={error} />}
      </td>
    </tr>
  );
}
