import { useState } from "react";
import { RefreshCw } from "lucide-react";
import { type Client, type Row } from "./client";
import { Panel, ErrorBox, ms, money, useData, CopyText } from "./common";
type Day = {
  day: string;
  requests: number;
  hits: number;
  unknown_calls: number;
  known_embedding_usd: number;
  baseline_usd: number | null;
  total_usd: number | null;
  net_usd: number | null;
};
function Ledger({ client }: { client: Client }) {
  const {
    value: days,
    error,
    refresh,
  } = useData<Day[]>(client.key, client.info.ledger ? "ledger" : "");
  if (!client.info.ledger)
    return (
      <Panel title="Daily costs">
        <p>
          Tenant reports require admin access and COST_DATABASE_URL. Use the
          ledger CLI to import the outbox.
        </p>
      </Panel>
    );
  const scale = Math.max(
    1e-12,
    ...(days || []).flatMap((d) => [
      Number(d.total_usd),
      Number(d.baseline_usd),
    ]),
  );
  return (
    <Panel title="Daily costs · tenant">
      <div className="row">
        <p>
          Last 30 reported UTC days · Live traffic · Run python -m costs flush
          to import pending usage.
        </p>
        <button onClick={refresh}>
          <RefreshCw />
        </button>
      </div>
      <ErrorBox error={error} />
      {days?.length ? (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                {[
                  "Day",
                  "Requests",
                  "Hits",
                  "Baseline",
                  "Total",
                  "Embeddings¹",
                  "Net saved",
                  "Unpriced calls",
                ].map((h) => (
                  <th key={h}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {days
                .slice()
                .reverse()
                .map((d) => (
                  <tr key={d.day}>
                    <td>{d.day}</td>
                    <td>{d.requests}</td>
                    <td>{d.hits}</td>
                    {[d.baseline_usd, d.total_usd].map((x, i) => (
                      <td key={i}>
                        {money(x)}
                        <div
                          className={"bar b" + i}
                          style={{ width: (100 * Number(x)) / scale + "%" }}
                        />
                      </td>
                    ))}
                    <td>{money(d.known_embedding_usd)}</td>
                    <td>{money(d.net_usd)}</td>
                    <td>{d.unknown_calls}</td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p>No report loaded.</p>
      )}
      <small>
        ¹ Known embedding charges only. Missing rates, baselines or overhead can
        leave totals and savings unavailable.
      </small>
    </Panel>
  );
}
export function Reports({ client, logs }: { client: Client; logs: boolean }) {
  const {
    value: rows = [],
    error,
    refresh,
  } = useData<Row[]>(client.key, "requests", 5000);
  const [filter, search] = useState(""),
    [selected, show] = useState(""),
    [status, choose] = useState("");
  const exact = rows.filter((r) => r.cache === "exact").length;
  const semantic = rows.filter((r) => r.cache === "semantic").length;
  const lookups = rows.filter((r) => r.cache !== "bypass").length;
  const outcome = (r: Row) => r.outcome || String(r.status || "interrupted");
  const match = rows.filter(
    (r) =>
      (!status || outcome(r) === status) &&
      [r.request_id, r.alias, r.model]
        .join(" ")
        .toLowerCase()
        .includes(filter.toLowerCase()),
  );
  const detail = rows.find((r) => r.request_id === selected);
  const times = rows.map((r) => r.duration_ms).sort((a, b) => a - b);
  const peak = Math.max(1, ...times);
  const known = rows.filter((r) => r.usd != null);
  const measured = rows.filter((r) => r.usage);
  const count = rows.length;
  return (
    <div className="page">
      <div className="row">
        <div>
          <h1>{logs ? "Request log" : "Analytics"}</h1>
          <p>
            Last 200 requests for your identity on this worker · Refreshes every
            5 seconds
          </p>
        </div>
        <button title="Refresh" onClick={refresh}>
          <RefreshCw />
        </button>
      </div>
      <ErrorBox error={error} />
      {!logs ? (
        <>
          <div className="stats">
            {[
              [
                "Requests",
                count,
                rows.filter((r) => r.outcome === "stop").length +
                  " completed normally",
              ],
              [
                "P95 latency",
                count ? ms(times[Math.ceil(count * 0.95) - 1]) : "—",
                "End to end",
              ],
              [
                "Tokens",
                measured.length
                  ? measured
                      .reduce((a, b) => a + b.usage!.total_tokens, 0)
                      .toLocaleString()
                  : "—",
                measured.length + " with usage",
              ],
              [
                "Known cost",
                known.length
                  ? money(known.reduce((a, b) => a + Number(b.usd), 0))
                  : "—",
                known.length + " priced requests",
              ],
            ].map(([name, v, n]) => (
              <section key={name}>
                <small>{name}</small>
                <h2>{v}</h2>
                <small>{n}</small>
              </section>
            ))}
          </div>
          <Panel title="Response time">
            {count ? (
              <>
                <div className="chart">
                  {rows
                    .slice(0, 50)
                    .reverse()
                    .map((r) => (
                      <i
                        key={r.request_id}
                        title={
                          new Date(r.at).toLocaleTimeString() +
                          " · " +
                          r.alias +
                          " · " +
                          ms(r.duration_ms)
                        }
                        style={{
                          height:
                            Math.max(2, (r.duration_ms / peak) * 100) + "%",
                        }}
                      />
                    ))}
                </div>
                <div className="row">
                  <small>Last {Math.min(count, 50)} requests</small>
                  <small>Latest · {ms(rows[0].duration_ms)}</small>
                </div>
              </>
            ) : (
              <p>Send a prompt in Playground to measure latency.</p>
            )}
          </Panel>
          <Panel title="Cache activity">
            <p>
              {exact} exact · {semantic} semantic · {lookups - exact - semantic}{" "}
              misses · {rows.length - lookups} bypassed
              {" · "}Hit rate{" "}
              {lookups
                ? (((exact + semantic) * 100) / lookups).toFixed(1) + "%"
                : "—"}
            </p>
            <p>
              {
                rows.filter(
                  (r) => r.route === "verified_small" && r.outcome === "stop",
                ).length
              }{" "}
              verified small-model responses ·{" "}
              {rows.filter((r) => r.route === "reference_fallback").length}{" "}
              fallbacks
            </p>
          </Panel>
          <Ledger client={client} />
        </>
      ) : (
        <>
          <div className="flex">
            <input
              aria-label="Search"
              placeholder="Search model or request ID"
              value={filter}
              onChange={(e) => search(e.target.value)}
            />
            <select
              aria-label="Outcome"
              value={status}
              onChange={(e) => choose(e.target.value)}
            >
              <option value="">All outcomes</option>
              {[...new Set(rows.map(outcome))].map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </div>
          <section className="scroll">
            <table>
              <thead>
                <tr>
                  {[
                    "Time",
                    "Model",
                    "Outcome",
                    "Cache",
                    "Tokens",
                    "Latency",
                    "Cost",
                    "Details",
                  ].map((h) => (
                    <th key={h}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {match.map((r) => (
                  <tr key={r.request_id}>
                    <td>{new Date(r.at).toLocaleTimeString()}</td>
                    <td>{r.alias || "—"}</td>
                    <td className={r.outcome === "stop" ? "ok" : "warning"}>
                      {outcome(r)}
                    </td>
                    <td>{r.cache}</td>
                    <td>{r.usage?.total_tokens ?? "—"}</td>
                    <td>{ms(r.duration_ms)}</td>
                    <td>{money(r.usd)}</td>
                    <td>
                      <button
                        onClick={() => show(detail === r ? "" : r.request_id)}
                      >
                        {detail === r ? "Close" : "Inspect"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!match.length && <p>No matching requests.</p>}
          </section>
          {detail && (
            <Panel title={detail.model || "Request"}>
              <div className="flex">
                <code>{detail.request_id}</code>
                <CopyText text={detail.request_id} />
              </div>
              <p>
                Route {detail.route?.replaceAll("_", " ")} · HTTP{" "}
                {detail.status} · {detail.stream ? "Streaming" : "Buffered"} ·{" "}
                {detail.attempts ?? 0} attempts · First text{" "}
                {ms(detail.first_text_ms)}
              </p>
              <p>
                Input {detail.usage?.prompt_tokens ?? "—"} · Output{" "}
                {detail.usage?.completion_tokens ?? "—"}
              </p>
            </Panel>
          )}
        </>
      )}
    </div>
  );
}
