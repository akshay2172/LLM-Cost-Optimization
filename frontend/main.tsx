import { useState } from "react";
import { createRoot } from "react-dom/client";
import {
  MessagesSquare,
  ChartNoAxesCombined,
  Logs,
  FlaskConical,
  KeyRound,
  LogOut,
  PanelLeft,
  ArrowRight,
  BookOpen,
  ChevronRight,
} from "lucide-react";
import { api, type Session, type Client } from "./client";
import { Brand, ErrorBox } from "./common";
import Playground from "./Playground";
import { Reports } from "./Reports";
import { Lab, Access } from "./Tools";
import "@fontsource-variable/inter";
import "./style.css";
function Waves() {
  return (
    <svg
      className="waves"
      viewBox="0 0 800 550"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <linearGradient id="light">
          <stop stopColor="#7665ff" />
          <stop offset=".55" stopColor="#c3a4ff" />
          <stop offset="1" stopColor="#4c6dff" />
        </linearGradient>
      </defs>
      {Array.from({ length: 46 }, (_, i) => (
        <path
          key={i}
          d={`M-10 ${150 + i * 6} C250 ${600 - i * 8} 480 ${-150 + i * 11} 820 ${130 + i * 5}`}
          stroke="url(#light)"
          strokeWidth="1.3"
          fill="none"
          opacity={0.9 - i * 0.016}
        />
      ))}
    </svg>
  );
}
function Login({ connect }: { connect: (client: Client) => void }) {
  const [error, fail] = useState(""),
    [busy, work] = useState(false);
  return (
    <main className="login">
      <div className="poster">
        <Brand />
        <div>
          <small>LLM GATEWAY</small>
          <h1>
            One place to test
            <br />
            and measure
            <br />
            your models.
          </h1>
        </div>
        <Waves />
      </div>
      <div className="entry">
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            work(true);
            fail("");
            const key = String(new FormData(e.currentTarget).get("key")).trim();
            try {
              connect({ key, info: await api<Session>(key, "session") });
            } catch {
              fail("Could not connect. Check the gateway token and try again.");
              work(false);
            }
          }}
        >
          <div className="mobile">
            <Brand />
          </div>
          <div className="symbol">
            <KeyRound />
          </div>
          <h1>Connect to Relay</h1>
          <p>Enter your gateway token to open the console.</p>
          <label>
            Gateway token
            <input
              name="key"
              type="password"
              required
              autoComplete="off"
              placeholder="Paste your gateway token"
            />
          </label>
          <ErrorBox error={error} />
          <button className="primary" disabled={busy}>
            {busy ? "Connecting…" : "Connect"}
            <ArrowRight />
          </button>
          <small>
            Use the token from your terminal or GATEWAY_KEYS_JSON. Keep your
            OpenRouter API key on the server.
          </small>
        </form>
      </div>
    </main>
  );
}
const pages = [
  "Playground",
  "Analytics",
  "Request log",
  "Policy lab",
  "API access",
];
function Workspace({
  client,
  disconnect,
}: {
  client: Client;
  disconnect: () => void;
}) {
  const [page, go] = useState(0),
    [collapsed, fold] = useState(false),
    [alias, select] = useState(
      Object.keys(client.info.models).find((a) => a !== "demo") || "demo",
    );
  function nav(n: number) {
    go(n);
    if (innerWidth < 800) fold(false);
  }
  return (
    <div className={"shell " + (collapsed ? "collapsed" : "")}>
      <aside>
        <Brand />
        <small>Workspace</small>
        {[
          MessagesSquare,
          ChartNoAxesCombined,
          Logs,
          FlaskConical,
          KeyRound,
        ].map((Icon, i) => (
          <button
            key={i}
            title={pages[i]}
            className={page === i ? "active" : ""}
            onClick={() => nav(i)}
          >
            <Icon />
            <span>{pages[i]}</span>
          </button>
        ))}
        <div className="spacer" />
        <a href="/docs" target="_blank" rel="noreferrer" title="API docs">
          <BookOpen />
          <span>API docs</span>
        </a>
        <button onClick={disconnect} title="Disconnect">
          <LogOut />
          <span>Disconnect</span>
        </button>
        <div className="account">
          <div>{client.info.tenant[0].toUpperCase()}</div>
          <span>
            {client.info.tenant}
            <small>{client.info.app}</small>
          </span>
        </div>
      </aside>
      <div className="shade" onClick={() => fold(false)} />
      <main className="workspace">
        <header className="row">
          <div className="flex">
            <button
              className="quiet"
              title="Toggle sidebar"
              onClick={() => fold(!collapsed)}
            >
              <PanelLeft />
            </button>
            <span className="wide">Console</span>
            <ChevronRight className="wide" />
            <strong>{pages[page]}</strong>
          </div>
          <div className="flex">
            <span className="dot" />
            {client.info.admin ? "Admin" : "Workspace"} session
          </div>
        </header>
        <div hidden={page !== 0} className="chat">
          <Playground client={client} alias={alias} select={select} />
        </div>
        {(page === 1 || page === 2) && (
          <Reports client={client} logs={page === 2} />
        )}
        {page === 3 && <Lab client={client} />}
        {page === 4 && <Access client={client} alias={alias} />}
      </main>
    </div>
  );
}
function App() {
  const [client, connect] = useState<Client>();
  return client ? (
    <Workspace client={client} disconnect={() => connect(undefined)} />
  ) : (
    <Login connect={connect} />
  );
}
createRoot(document.getElementById("root")!).render(<App />);
