import { useState } from "react";
import { Panel, ErrorBox, useData, CopyText } from "./common";
import { api, type Client } from "./client";
type Fixture = {
  id: string;
  question: string;
  answer: string;
  expires: number;
};
type Scores = {
  accepted: number;
  wrong: number;
  total: number;
  precision: number | null;
  errors: {
    query_id: string;
    kind: string;
    question: string;
    retrieved: string;
    similarity: number;
  }[];
};
type Replay = {
  cosine: Scores;
  policy: Scores;
  arms: Record<
    string,
    {
      correct: number;
      cases: number;
      input_tokens: number;
      small_calls: number;
      vs_reference_full: { losses: string[] };
    }
  >;
};
function Fixtures({ client }: { client: Client }) {
  const [rows, set] = useState<Fixture[]>([]),
    [error, fail] = useState(""),
    [busy, work] = useState(false),
    [ttl, time] = useState(120);
  async function run(action: string, id = "") {
    work(true);
    fail("");
    try {
      set(
        await api(
          client.key,
          "fixtures?action=" + action + "&seconds=" + ttl + "&entry=" + id,
          "POST",
        ),
      );
    } catch (e) {
      fail((e as Error).message);
      set([]);
    } finally {
      work(false);
    }
  }
  return (
    <Panel title="Redis sandbox">
      {client.info.redis ? (
        <>
          <p>
            Manage two reviewed examples with synthetic vectors. Loading
            examples replaces the current sandbox.
          </p>
          <div className="flex wrap">
            <select
              aria-label="Lifetime"
              value={ttl}
              onChange={(e) => time(+e.target.value)}
            >
              {[10, 60, 120, 600].map((t) => (
                <option key={t} value={t}>
                  {t} seconds
                </option>
              ))}
            </select>
            <button disabled={busy} onClick={() => run("seed")}>
              Load examples
            </button>
            <button disabled={busy} onClick={() => run("inspect")}>
              Inspect
            </button>
            <button disabled={busy} onClick={() => run("invalidate")}>
              Invalidate scope
            </button>
          </div>
          <ErrorBox error={error} />
          {rows.map((r) => (
            <section key={r.id}>
              <strong>{r.question}</strong>
              <p>{r.answer}</p>
              <div className="row">
                <small>
                  Expires at {new Date(r.expires).toLocaleTimeString()}
                </small>
                <button disabled={busy} onClick={() => run("quarantine", r.id)}>
                  Quarantine
                </button>
              </div>
            </section>
          ))}
          <small>
            {rows.length} entries in last snapshot · Inspect to check expiry.
          </small>
        </>
      ) : (
        <p>Requires a configured admin key and REDIS_URL with Redis Search.</p>
      )}
    </Panel>
  );
}
function LiveControls({ client }: { client: Client }) {
  const [status, set] = useState("");
  async function clear() {
    if (
      !confirm(
        "Invalidate all live cache entries and pending reviews across all tenants on this worker?",
      )
    )
      return;
    try {
      await api(client.key, "cache", "DELETE");
      set("Live entries invalidated.");
    } catch (e) {
      set((e as Error).message);
    }
  }
  return (
    <Panel title="Live optimization">
      <p>
        {client.info.live_cache
          ? "Redis configured · Approved single-turn responses only"
          : "Set REDIS_URL to enable reuse"}{" "}
        ·{" "}
        {client.info.small_model
          ? "Candidate model " +
            client.info.small_model +
            " requires lower active input and output rates."
          : "No cheaper deployment configured."}
      </p>
      {client.info.live_cache && client.info.admin && (
        <button onClick={clear}>Invalidate live cache</button>
      )}
      <small>{status}</small>
    </Panel>
  );
}
export function Lab({ client }: { client: Client }) {
  const [encoder, set] = useState("l6"),
    [threshold, slide] = useState(0.92),
    [query, run] = useState("replay");
  const { value: v, error } = useData<Replay>(client.key, query);
  return (
    <div className="page">
      <h1>Policy lab</h1>
      <p>
        Replay recorded development cases. Changes here never affect live
        answers.
      </p>
      <Panel title="Semantic cache">
        <div className="flex wrap">
          <select
            value={encoder}
            aria-label="Encoder"
            onChange={(e) => set(e.target.value)}
          >
            <option value="l6">MiniLM L6</option>
            <option value="l3">MiniLM L3</option>
          </select>
          <label className="flex">
            Cosine {threshold.toFixed(3)}
            <input
              type="range"
              min=".7"
              max="1"
              step=".005"
              value={threshold}
              onChange={(e) => slide(+e.target.value)}
            />
          </label>
          <button
            className="primary"
            onClick={() =>
              run("replay?encoder=" + encoder + "&threshold=" + threshold)
            }
          >
            Run comparison
          </button>
        </div>
        <ErrorBox error={error} />
        {v && (
          <>
            <div className="scroll">
              <table>
                <thead>
                  <tr>
                    <th>Last run</th>
                    <th>Accepted</th>
                    <th>False hits</th>
                    <th>Precision</th>
                  </tr>
                </thead>
                <tbody>
                  {[v.cosine, v.policy].map((s, i) => (
                    <tr key={i}>
                      <td>{i ? "Your policy" : "Cosine only"}</td>
                      <td>
                        {s.accepted} / {s.total}
                      </td>
                      <td className={s.wrong ? "warning" : "ok"}>{s.wrong}</td>
                      <td>
                        {s.precision == null
                          ? "—"
                          : (100 * s.precision).toFixed(1) + "%"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <details>
              <summary>Inspect false hits</summary>
              {[v.cosine, v.policy].map((s, i) =>
                s.errors.map((e) => (
                  <section key={i + e.query_id}>
                    <small>
                      {i ? "Policy" : "Cosine"} · {e.kind} ·{" "}
                      {e.similarity.toFixed(3)}
                    </small>
                    <p>{e.question}</p>Matched “{e.retrieved}”
                  </section>
                )),
              )}
            </details>
          </>
        )}
      </Panel>
      <Panel title="Routing and compression">
        <p>
          Losses count previously correct answers that became incorrect relative
          to the full reference prompt.
        </p>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Strategy</th>
                <th>Correct</th>
                <th>Losses</th>
                <th>Input tokens</th>
                <th>Small calls</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(v?.arms || {}).map(([name, a]) => (
                <tr key={name}>
                  <td>{name.replaceAll("_", " ")}</td>
                  <td>
                    {a.correct} / {a.cases}
                  </td>
                  <td>{a.vs_reference_full.losses.length}</td>
                  <td>{a.input_tokens}</td>
                  <td>{a.small_calls}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>
      <Fixtures client={client} />
    </div>
  );
}
type Grant = { id: string; alias: string; expires: number };
export function Access({ client, alias }: { client: Client; alias: string }) {
  const { info, key } = client;
  const {
    value: keys,
    error,
    refresh,
  } = useData<Grant[]>(key, info.admin ? "keys" : "", 15000);
  const [secret, show] = useState(""),
    [problem, fail] = useState(""),
    [model, pick] = useState(alias),
    [minutes, time] = useState(60);
  async function manage(id?: string) {
    fail("");
    show("");
    try {
      if (id) await api(key, "keys/" + id, "DELETE");
      else
        show(
          (
            await api<{ token: string }>(key, "keys", "POST", {
              alias: model,
              minutes,
            })
          ).token,
        );
      refresh();
    } catch (e) {
      fail((e as Error).message);
    }
  }
  const snippet =
    'import os, httpx\n\nr = httpx.post(\n    "' +
    location.origin +
    '/v1/chat/completions",\n    headers={"Authorization": "Bearer " + os.environ["GATEWAY_TOKEN"]},\n    json={"model": "' +
    model +
    '", "messages": [{"role": "user", "content": "Hello"}]},\n    timeout=60,\n)\nr.raise_for_status()\nprint(r.json()["choices"][0]["message"]["content"])';
  return (
    <div className="page">
      <h1>API access</h1>
      <p>
        Provider secrets stay on the gateway. Use a gateway token in your app.
      </p>
      <Panel title="Deployments">
        <div className="scroll">
          <table>
            <tbody>
              {Object.entries(info.models).map(([name, d]) => (
                <tr key={name}>
                  <td>{name}</td>
                  <td>{d.model}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p>
          {info.limits.rpm} attempts/min per tenant and deployment ·{" "}
          {info.limits.concurrent} concurrent per deployment ·{" "}
          {info.limits.deadline_s}s deadline
        </p>
        <small>
          Accounting {info.accounting ? "enabled" : "disabled"} · Choose auto
          for optimization, or pin a provider. Delegated keys use the reference
          model for auto.
        </small>
      </Panel>
      {info.models.auto && <LiveControls client={client} />}
      <Panel title="Integration">
        <div className="flex wrap">
          <select
            aria-label="Deployment"
            value={model}
            onChange={(e) => pick(e.target.value)}
          >
            {Object.keys(info.models).map((a) => (
              <option key={a}>{a}</option>
            ))}
          </select>
          <CopyText text={snippet} label="Copy Python" />
        </div>
        <pre>{snippet}</pre>
      </Panel>
      <Panel title="Temporary keys">
        {info.admin ? (
          <>
            <p>
              Chat only · Selected deployment · Shared tenant limits · All keys
              expire on restart.
            </p>
            <div className="flex wrap">
              <select
                aria-label="Expiration"
                value={minutes}
                onChange={(e) => time(+e.target.value)}
              >
                {[15, 60, 1440].map((t) => (
                  <option key={t} value={t}>
                    {t} minutes
                  </option>
                ))}
              </select>
              <button onClick={() => manage()}>Issue key for {model}</button>
            </div>
            {secret && (
              <section>
                <p>Copy this token now. It cannot be retrieved again.</p>
                <code>{secret}</code>
                <CopyText text={secret} />
                <button onClick={() => show("")}>Hide</button>
              </section>
            )}
            <ErrorBox error={problem || error} />
            {keys?.map((k) => (
              <div className="row" key={k.id}>
                <p>
                  {k.alias} · {k.id} · Expires{" "}
                  {new Date(k.expires * 1000).toLocaleString()}
                </p>
                <button onClick={() => manage(k.id)}>Revoke</button>
              </div>
            ))}
          </>
        ) : (
          <p>
            Only the gateway administrator can issue or revoke temporary keys.
          </p>
        )}
      </Panel>
    </div>
  );
}
