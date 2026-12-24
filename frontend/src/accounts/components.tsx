import { useId, useState, type FormEvent, type ReactNode } from "react";
import { accountError, AccountError } from "./api";

export function Panel({ title, description, children }: {
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <section className="account-panel">
      <h2>{title}</h2>
      {description && <p className="account-muted">{description}</p>}
      {children}
    </section>
  );
}

export function ErrorMessage({ error }: { error: AccountError | null }) {
  if (!error) return null;
  return (
    <div className="account-feedback error" role="alert">
      {error.message}
      {error.blockers.map((reason, index) => <small key={index}>{reason}</small>)}
      {error.requestId && <small>请求编号 {error.requestId}</small>}
    </div>
  );
}

export function ActionForm({ submit, children, label, back, disabled }: {
  submit(values: FormData): Promise<void>;
  children: ReactNode;
  label: string;
  back?: () => void;
  disabled?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<AccountError | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    setBusy(true);
    setError(null);
    try {
      await submit(values);
      form.reset();
    } catch (failure) {
      setError(accountError(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form method="post" onSubmit={handleSubmit} aria-busy={busy}>
      <fieldset className="account-fields" disabled={busy || disabled}>
        {children}
        <ErrorMessage error={error} />
        <div className="account-actions">
          <button className="primary" type="submit">{busy ? "处理中…" : label}</button>
          {back && <button type="button" onClick={back}>取消</button>}
        </div>
      </fieldset>
    </form>
  );
}

export function PasswordField() {
  return <TextField label="当前密码" name="current_password" type="password" autoComplete="current-password" />;
}

export function TextField({ label, name, type = "text", autoComplete, hint }: {
  label: string;
  name: string;
  type?: "text" | "password";
  autoComplete?: string;
  hint?: string;
}) {
  const id = useId();
  return (
    <label>
      <span id={id}>{label}</span>
      <input name={name} type={type} autoComplete={autoComplete} aria-labelledby={id}
        aria-describedby={hint ? id + "-hint" : undefined} required />
      {hint && <small id={id + "-hint"}>{hint}</small>}
    </label>
  );
}

export function value(values: FormData, name: string): string {
  const entry = values.get(name);
  if (typeof entry !== "string" || !entry) throw new AccountError("请补充必填信息。");
  return entry;
}

export function confirmedPassword(values: FormData): string {
  const password = value(values, "new_password");
  if (password !== value(values, "confirm_password")) throw new AccountError("两次输入的密码不一致。");
  return password;
}

export function IdentityFields() {
  return (
    <>
      <TextField label="登录名" name="username" autoComplete="off" />
      <TextField label="显示名" name="display_name" autoComplete="off" />
    </>
  );
}

export function NewPasswordFields() {
  return (
    <>
      <TextField label="新密码" name="new_password" type="password" autoComplete="new-password" />
      <TextField label="再次输入新密码" name="confirm_password" type="password" autoComplete="new-password" />
    </>
  );
}

const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });

export function displayDate(timestamp: string): string {
  const date = new Date(timestamp);
  return Number.isNaN(date.getTime()) ? timestamp : dateFormat.format(date);
}
