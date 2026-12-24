import { AccountError, newToken, type Accounts, type Member, type Session, type Transfer } from "./api";

type MockUser = Member & { password: string };
const store = { id: "mock-store", name: "开发演示店铺" };
const users: MockUser[] = [];
const invites = new Map<string, MockUser>();
const resets = new Map<string, MockUser>();
let signedIn: MockUser | null = null;
let pending: Transfer | null = null;

function safeUser({ password: _password, ...safe }: MockUser): Member {
  return safe;
}

function current(): MockUser {
  if (!signedIn || signedIn.status !== "active") throw new AccountError("请先登录。", "login_required");
  return signedIn;
}

function owner(): MockUser {
  const user = current();
  if (user.role !== "owner") throw new AccountError("仅负责人可执行此操作。", "access_denied");
  return user;
}

function session(user: MockUser): Session {
  return {
    user: safeUser(user),
    store,
    csrf_token: "development-csrf",
    pending_transfer: pending && [pending.owner_id, pending.target_id].includes(user.id) ? pending : null,
  };
}

function operator(member: Member, status: Member["status"]): MockUser {
  owner();
  const user = users.find((candidate) => candidate.id === member.id && candidate.role === "operator");
  if (!user || user.status !== status || user.version !== member.version) {
    throw new AccountError("成员资料已更新。", "version_conflict");
  }
  return user;
}

function retire(tokens: Map<string, MockUser>, user: MockUser) {
  for (const [token, issued] of tokens) if (issued === user) tokens.delete(token);
}

function issue(tokens: Map<string, MockUser>, user: MockUser) {
  retire(tokens, user);
  const token = newToken();
  tokens.set(token, user);
  return { member: safeUser(user), token };
}

export const mockAccounts: Accounts = {
  async projectRequest() {
    throw new Error("项目需要连接服务端");
  },
  async eventRequest() {
    throw new AccountError("日志需要连接店铺服务。");
  },
  async bootstrap() { return { initialized: users.length > 0 }; },
  async setup(input) {
    if (users.length) throw new AccountError("店铺已初始化。", "already_initialized");
    const { username, display_name, password, store_name } = input;
    store.name = store_name;
    users.push({ id: "mock-owner", username, display_name, role: "owner", status: "active", version: 1, password });
  },
  async login(username, password) {
    const user = users.find((candidate) => candidate.username.toLowerCase() === username.trim().toLowerCase());
    if (!user || user.password !== password || user.status !== "active") throw new AccountError("账号或密码无效。", "invalid_credentials");
    signedIn = user;
    return session(user);
  },
  async session() { return session(current()); },
  async logout() { current(); signedIn = null; },
  async sessions() {
    current();
    const date = new Date().toISOString();
    return [{ id: "mock-session", current: true, created_at: date, last_seen_at: date,
      expires_at: new Date(Date.now() + 86400000).toISOString() }];
  },
  async revokeSession() { throw new AccountError("会话不存在。", "session_not_found"); },
  async reauthenticate(password) {
    if (current().password !== password) throw new AccountError("账号或密码无效。", "invalid_credentials");
  },
  async acceptInvitation(token, password) {
    const user = invites.get(token);
    if (!user || user.status !== "invited") throw new AccountError("邀请已失效。", "invitation_invalid");
    invites.delete(token);
    user.password = password;
    user.status = "active";
    user.version += 1;
  },
  async changePassword(currentPassword, newPassword) {
    const user = current();
    if (user.password !== currentPassword) throw new AccountError("账号或密码无效。", "invalid_credentials");
    user.password = newPassword;
    user.version += 1;
    retire(resets, user);
    signedIn = null;
  },
  async resetPassword(token, password) {
    const user = resets.get(token);
    if (!user || user.status !== "active") throw new AccountError("重置码已失效。", "reset_invalid");
    retire(resets, user);
    user.password = password;
    user.version += 1;
    if (signedIn === user) signedIn = null;
  },
  async members() { return { members: users.map(safeUser), pending_transfer: session(owner()).pending_transfer }; },
  async addMember(username, displayName) {
    owner();
    if (users.some((user) => user.username.toLowerCase() === username.toLowerCase())) {
      throw new AccountError("登录标识已存在。", "username_taken");
    }
    const user: MockUser = { id: crypto.randomUUID(), username, display_name: displayName,
      role: "operator", status: "invited", version: 1, password: "" };
    users.push(user);
    return issue(invites, user);
  },
  async issueMemberToken(member, reset) {
    return issue(reset ? resets : invites, operator(member, reset ? "active" : "invited"));
  },
  async revokeMemberToken(member, reset) {
    const user = operator(member, reset ? "active" : "invited");
    retire(reset ? resets : invites, user);
    return safeUser(user);
  },
  async memberImpact(id) {
    owner();
    if (!users.some((user) => user.id === id)) throw new AccountError("成员不存在。", "member_not_found");
    return { assignments: [] };
  },
  async reassignMember(member, targetId) {
    const user = operator(member, "active");
    if (!users.some((target) => target !== user && target.id === targetId && target.status === "active")) {
      throw new AccountError("请选择可用的其他成员。", "invalid_assignment_target");
    }
    user.version += 1;
    return safeUser(user);
  },
  async disableMember(member) {
    const user = operator(member, "active");
    if (pending?.target_id === user.id) throw new AccountError("请先取消负责人移交。", "transfer_pending");
    user.status = "disabled";
    user.version += 1;
    retire(resets, user);
    return safeUser(user);
  },
  async enableMember(member) {
    const user = operator(member, "disabled");
    user.status = "active";
    user.version += 1;
    return safeUser(user);
  },
  async transferOwner(member) {
    const user = operator(member, "active");
    if (pending) throw new AccountError("已有负责人移交请求尚未处理。", "transfer_pending");
    pending = { id: crypto.randomUUID(), owner_id: owner().id, target_id: user.id };
    return pending;
  },
  async acceptTransfer(id) {
    const user = current();
    if (pending?.id !== id || pending.target_id !== user.id) {
      throw new AccountError("当前账号没有待确认的负责人移交。", "transfer_unavailable");
    }
    const previous = users.find((candidate) => candidate.id === pending?.owner_id);
    if (!previous) throw new AccountError("移交请求已失效。", "transfer_unavailable");
    previous.role = "operator";
    previous.version += 1;
    user.role = "owner";
    user.version += 1;
    pending = null;
    signedIn = null;
  },
  async cancelTransfer(id) {
    if (pending?.id !== id || pending.owner_id !== owner().id) {
      throw new AccountError("当前账号没有可撤销的移交。", "transfer_unavailable");
    }
    pending = null;
  },
};
