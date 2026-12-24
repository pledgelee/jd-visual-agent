import { useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";
import { accountError, createAccounts, type AccountError, type Session } from "./accounts/api";
import { ErrorMessage } from "./accounts/components";
import { Dashboard } from "./accounts/Dashboard";
import { PublicPage } from "./accounts/PublicPage";
import { parseEventLocation } from "./events/eventQuery";

type Loading = { kind: "loading"; restore: boolean; notice?: string };
type View = Loading | { kind: "failed"; retry: Loading; error: AccountError } |
  { kind: "public"; initialized: boolean; notice?: string } | { kind: "private"; identity: Session };

function App() {
  const [view, setView] = useState<View>({ kind: "loading", restore: true });
  const [hash, setHash] = useState(window.location.hash);

  const returnToLogin = useCallback((notice: string) => {
    window.location.hash = "/login";
    setHash("#/login");
    setView({ kind: "loading", restore: false, notice });
  }, []);

  const [api] = useState(() => createAccounts(() => returnToLogin("会话已失效，请重新登录。")));

  useEffect(() => {
    const handleHash = () => setHash(window.location.hash);
    window.addEventListener("hashchange", handleHash);
    return () => window.removeEventListener("hashchange", handleHash);
  }, []);

  useEffect(() => {
    if (view.kind !== "loading") return;
    let active = true;

    async function load(pending: Loading) {
      try {
        if (pending.restore) {
          try {
            const identity = await api.session();
            if (active) setView({ kind: "private", identity });
            return;
          } catch (failure) {
            if (accountError(failure).code !== "login_required") throw failure;
          }
        }
        if (!active) return;
        const { initialized } = await api.bootstrap();
        if (active) setView({ kind: "public", initialized, notice: pending.notice });
      } catch (failure) {
        if (active) setView({ kind: "failed", retry: pending, error: accountError(failure) });
      }
    }

    void load(view);
    return () => { active = false; };
  }, [api, view]);

  const refreshIdentity = useCallback(async () => {
    const identity = await api.session();
    setView((current) => current.kind === "private"
      ? { kind: "private", identity }
      : current);
  }, [api]);

  if (view.kind === "private") {
    return <Dashboard key={view.identity.user.id} api={api} identity={view.identity}
      onSessionEnded={returnToLogin} refreshIdentity={refreshIdentity}
      eventLocation={parseEventLocation(hash)} />;
  }

  return (
    <main className="workspace account-public account-stack">
      {view.kind === "loading" && <p className="account-feedback" role="status">正在连接店铺…</p>}
      {view.kind === "failed" && (
        <section className="account-panel account-stack">
          <ErrorMessage error={view.error} />
          <button type="button" onClick={() => setView(view.retry)}>重试连接</button>
        </section>
      )}
      {view.kind === "public" && (
        <>
          {view.notice && <p className="account-feedback" role="status">{view.notice}</p>}
          <PublicPage api={api} page={hash.slice(2) || "login"} initialized={view.initialized}
            onLogin={(identity) => setView({ kind: "private", identity })} onDone={returnToLogin} />
        </>
      )}
    </main>
  );
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<App />);
