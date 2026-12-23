import { AccountError, type Accounts, type Member, type Session } from "./api";

type MockUser = Member & { password: string };
let initialized = false;
let owner: MockUser | null = null;
let currentUser: MockUser | null = null;
let members: MockUser[] = [];
let invites = new Map<string, MockUser>();
let resetTokens = new Map<string, MockUser>();
let pendingTransfer: string | null = null;

function session(user: MockUser): Session {
  return {
    user: { id: user.id, username: user.username, display_name: user.display_name, role: user.role, status: user.status },
    store: { name: "开发演示店铺" },
    csrf_token: "development-csrf",
    pending_transfer: user.id === pendingTransfer ? { id: "mock-transfer", target_id: user.id } : null,
  };
}

function safeUser(user: MockUser): Member {
  const { password: _password, ...safe } = user;
  return safe;
}

export const mockAccounts: Accounts = {
  async bootstrap() { return { initialized }; },
  async setup(input) {
    if (initialized) throw new AccountError("店铺已初始化。", "already_initialized");
    initialized = true;
    owner = { id: "mock-owner", username: input.username, display_name: input.display_name, role: "owner", status: "active", version: 1, password: input.password };
  },
  async login(username, password) {
    const user = [owner, ...members].find((candidate) => candidate?.username.toLowerCase() === username.trim().toLowerCase());
    if (!user || user.password !== password || user.status !== "active") throw new AccountError("账号或密码无效。", "invalid_credentials");
    currentUser = user;
    return session(user);
  },
  async session() {
    if (!currentUser || currentUser.status !== "active") throw new AccountError("请先登录。", "login_required");
    return session(currentUser);
  },
  async logout() { currentUser = null; },
  async sessions() {
    if (!currentUser) throw new AccountError("请先登录。", "login_required");
    const date = new Date().toISOString();
    return [{ id: "mock-session", current: true, created_at: date, last_seen_at: date,
      expires_at: new Date(Date.now() + 86400000).toISOString() }];
  },
  async revokeSession() { throw new AccountError("开发模拟目前仅支持退出当前会话。", "not_implemented"); },
  async reauthenticate(password) {
    if (!currentUser || currentUser.password !== password) throw new AccountError("账号或密码无效。", "invalid_credentials");
  },
  async acceptInvitation(token, password) {
    const member = invites.get(token);
    if (!member) throw new AccountError("邀请码无效或已使用。", "invalid_invitation");
    invites.delete(token);
    member.password = password;
    member.status = "active";
  },
  async changePassword(currentPassword, newPassword) {
    if (!currentUser || currentUser.password !== currentPassword) throw new AccountError("当前密码错误。", "invalid_credentials");
    currentUser.password = newPassword;
  },
  async resetPassword(token, newPassword) {
    const member = resetTokens.get(token);
    if (!member) throw new AccountError("重置码无效或已使用。", "invalid_reset_token");
    resetTokens.delete(token);
    member.password = newPassword;
    member.status = "active";
    return {};
  },
  async members() {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以查看成员。", "forbidden");
    return members.map(safeUser);
  },
  async addMember(username, displayName) {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以新增成员。", "forbidden");
    if (members.some((member) => member.username.toLowerCase() === username.toLowerCase())) throw new AccountError("登录名已存在。", "username_exists");
    const member: MockUser = { id: `mock-member-${members.length + 1}`, username, display_name: displayName, role: "operator", status: "invited", version: 1, password: "" };
    const token = `mock-invitation-${members.length + 1}`;
    members = [...members, member];
    invites.set(token, member);
    return { member: safeUser(member), invitation_token: token };
  },
  async issueMemberToken(id, reset) {
    const member = members.find((candidate) => candidate.id === id);
    if (currentUser?.role !== "owner" || !member) throw new AccountError("仅负责人可以管理成员凭证。", "forbidden");
    const token = "mock-" + (reset ? "reset-" : "invite-") + crypto.randomUUID();
    if (reset) resetTokens.set(token, member); else invites.set(token, member);
    return { member: safeUser(member), one_time_token: token };
  },
  async revokeMemberToken(id, reset) {
    const member = members.find((candidate) => candidate.id === id);
    if (currentUser?.role !== "owner" || !member) throw new AccountError("仅负责人可以管理成员凭证。", "forbidden");
    const tokens = reset ? resetTokens : invites;
    for (const [token, issued] of tokens) if (issued.id === id) tokens.delete(token);
  },
  async memberImpact(id) {
    if (currentUser?.role !== "owner" || !members.some((member) => member.id === id)) {
      throw new AccountError("仅负责人可以查看成员任务。", "forbidden");
    }
    return { assignments: [] };
  },
  async reassignMember(id, targetId) {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以转交任务。", "forbidden");
    const member = members.find((candidate) => candidate.id === id);
    if (!member || !members.some((candidate) => candidate.id === targetId && candidate.status === "active")) {
      throw new AccountError("目标成员无效。", "invalid_assignment_target");
    }
    member.version += 1;
    return safeUser(member);
  },
  async disableMember(id) {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以停用成员。", "forbidden");
    const member = members.find((candidate) => candidate.id === id);
    if (member) member.status = "disabled";
  },
  async enableMember(id) {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以启用成员。", "forbidden");
    const member = members.find((candidate) => candidate.id === id);
    if (member) { member.status = "active"; member.version += 1; }
  },
  async transferOwner(id) {
    if (currentUser?.role !== "owner") throw new AccountError("仅负责人可以发起负责人移交。", "forbidden");
    const member = members.find((candidate) => candidate.id === id && candidate.status === "active");
    if (!member) throw new AccountError("请选择已激活成员。", "invalid_target");
    pendingTransfer = member.id;
  },
  async acceptTransfer(id) {
    if (id !== "mock-transfer" || currentUser?.id !== pendingTransfer) {
      throw new AccountError("当前账号没有待确认的负责人移交。", "transfer_unavailable");
    }
    if (owner) {
      owner.role = "operator";
      owner.version += 1;
    }
    const nextOwner = members.find((member) => member.id === pendingTransfer);
    if (!nextOwner) throw new AccountError("目标成员不存在。", "member_not_found");
    nextOwner.role = "owner";
    nextOwner.version += 1;
    owner = nextOwner;
    currentUser = null;
    pendingTransfer = null;
  },
  async cancelTransfer(id) {
    if (currentUser?.role !== "owner" || id !== "mock-transfer") {
      throw new AccountError("当前账号没有可撤销的移交。", "transfer_unavailable");
    }
    pendingTransfer = null;
  },
};
