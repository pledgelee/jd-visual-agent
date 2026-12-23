import { accountError, type Accounts, type Session } from "./api";
import { ActionForm, confirmedPassword, IdentityFields, NewPasswordFields, TextField, value } from "./components";

const pages = {
  setup: ["首次设置", "使用运维提供的初始化码创建店铺和负责人账号。"],
  login: ["登录店铺", "使用负责人或运营账号进入工作区。"],
  accept: ["接受邀请", "使用负责人提供的一次性邀请码，设置自己的登录密码。"],
  reset: ["重置密码", "运营请向负责人索取一次性重置码。负责人忘记密码请联系主机运维。"],
};

export function PublicPage({ api, page, initialized, onLogin, onDone }: {
  api: Accounts;
  page: string;
  initialized: boolean;
  onLogin(identity: Session): void;
  onDone(message: string): void;
}) {
  const mode = !initialized ? "setup" : page === "accept" || page === "reset" ? page : "login";
  const [title, description] = pages[mode];

  async function submit(data: FormData) {
    if (mode === "login") {
      onLogin(await api.login(value(data, "username").trim(), value(data, "password")));
      return;
    }
    const password = confirmedPassword(data);
    if (mode === "setup") {
      try {
        await api.setup({
          setup_code: value(data, "setup_code").trim(),
          store_name: value(data, "store_name").trim(),
          username: value(data, "username").trim(),
          display_name: value(data, "display_name").trim(),
          password,
        });
      } catch (failure) {
        if (accountError(failure).code !== "already_initialized") throw failure;
        onDone("店铺已初始化，请登录。");
        return;
      }
      onDone("店铺已创建，请使用负责人账号登录。");
    } else if (mode === "accept") {
      await api.acceptInvitation(value(data, "token").trim(), password);
      onDone("账号已激活，请使用负责人提供的登录名和新密码登录。");
    } else {
      await api.resetPassword(value(data, "token").trim(), password);
      onDone("密码已重置，旧会话已退出。请使用新密码登录。");
    }
  }

  return (
    <section className="account-panel">
      <header className="account-header">
        <h1>{title}</h1>
        <p className="account-muted">{description}</p>
      </header>
      <ActionForm key={mode} submit={submit} label={mode === "setup" ? "创建店铺" : mode === "accept" ? "激活账号" : mode === "login" ? "登录" : "重置密码"}>
        {mode === "login" ? (
          <>
            <TextField name="username" label="登录名" autoComplete="username" />
            <TextField name="password" label="密码" type="password" autoComplete="current-password" />
          </>
        ) : (
          <>
            {mode === "setup" ? (
              <>
                <TextField name="setup_code" label="初始化码" type="password" autoComplete="off" />
                <TextField name="store_name" label="店铺名称" autoComplete="organization" />
                <IdentityFields />
              </>
            ) : (
              <TextField name="token" label={mode === "accept" ? "邀请码" : "重置码"} type="password" autoComplete="off"
                hint={mode === "accept" ? "邀请码过期或已撤销时，请联系负责人重新发放。" : undefined} />
            )}
            <NewPasswordFields />
          </>
        )}
      </ActionForm>
      {initialized && (
        <nav className="account-actions account-secondary" aria-label="账号帮助">
          {mode === "login" ? <>
            <a href="#/accept">首次使用，接受邀请</a>
            <a href="#/reset">忘记密码</a>
          </> : <a href="#/login">返回登录</a>}
        </nav>
      )}
    </section>
  );
}
