import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { createAccounts, type Session } from "../../../frontend/src/accounts/api";
import { EventsPanel, eventHref, parseEventLocation } from "../../../frontend/src/events/EventsPanel";
import "../../../frontend/src/styles.css";

function Fixture() {
  const [identity, setIdentity] = useState<Session>();
  const [notice, setNotice] = useState("正在读取会话…");
  const [hash, setHash] = useState(window.location.hash);
  const [api] = useState(() => createAccounts(() => {
    setIdentity(undefined);
    setNotice("会话已失效");
  }));

  useEffect(() => {
    api.session().then(setIdentity).catch(() => setNotice("请先登录"));
    const navigate = () => setHash(window.location.hash);
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, [api]);

  // The protected request is closed over the account session in the fixture build.
  const request = (api as typeof api & {
    eventRequest: import("../../../frontend/src/events/EventsPanel").EventRequest;
  }).eventRequest;
  const location = parseEventLocation(hash);
  return (
    <main className="workspace account-stack">
      <h1>T-26 浏览器验收</h1>
      {identity ? <>
        <p>{identity.user.display_name}</p>
        {location ? <EventsPanel location={location} role={identity.user.role}
          request={request} reauthenticate={api.reauthenticate} /> : identity.user.role === "owner" &&
          <a href={eventHref({ view: "audit" })}>操作审计</a>}
      </> : <p role="status">{notice}</p>}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(<Fixture />);
