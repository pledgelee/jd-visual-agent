import { useEffect, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";
import { createAccounts, type Session } from "./accounts/api";
import { Dashboard } from "./accounts/Dashboard";
import { PublicPage } from "./accounts/PublicPage";

function App() {
  const api = useMemo(() => createAccounts(), []);
  const [identity, setIdentity] = useState<Session | null>(null);
  const [initialized, setInitialized] = useState(true);
  const [page, setPage] = useState(window.location.hash.slice(2) || "login");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const handleHash = () => setPage(window.location.hash.slice(2) || "login");
    window.addEventListener("hashchange", handleHash);
    return () => window.removeEventListener("hashchange", handleHash);
  }, []);

  useEffect(() => {
    api.session().then(setIdentity).catch(async () => {
      try { setInitialized((await api.bootstrap()).initialized); }
      catch { setInitialized(true); }
    });
  }, [api]);

  async function logout() { await api.logout(); setIdentity(null); setPage("login"); window.location.hash = "/login"; }
  if (identity) return <Dashboard api={api} identity={identity} onLogout={logout} />;

  return (
    <main className="workspace account-public account-stack">
      {notice && <p className="account-feedback" role="status">{notice}</p>}
      <PublicPage api={api} page={page} initialized={initialized} onLogin={async () => setIdentity(await api.session())}
        onDone={(message) => { setNotice(message); setPage("login"); window.location.hash = "/login"; }} />
    </main>
  );
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<App />);
