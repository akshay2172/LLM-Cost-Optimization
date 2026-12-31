import { lazy, Suspense, useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  ArrowUpRight,
  Square,
  RotateCcw,
  Plus,
  SlidersHorizontal,
  X,
  CodeXml,
  Database,
  Table2,
  ChevronDown,
} from "lucide-react";
import { api, complete, type Client, type Turn } from "./client";
import { CopyText, Mark, ms, ErrorBox } from "./common";
const Answer = lazy(() => import("./Answer"));
const prompts = [
  ["Explain a concept", "What is semantic caching?", Database],
  [
    "Generate code",
    "Write a Python function to calculate cosine similarity. Include tests.",
    CodeXml,
  ],
  [
    "Compare options",
    "Compare Redis and PostgreSQL in a Markdown table.",
    Table2,
  ],
] as const;
function Review({ client, turn }: { client: Client; turn: Turn }) {
  const [status, set] = useState("");
  async function approve() {
    if (
      !confirm(
        "Approve this entire response for reuse with equivalent questions? Only approve correct, stable, non-sensitive answers.",
      )
    )
      return;
    set("Saving…");
    try {
      await api(client.key, "cache/" + turn.id, "POST", {
        answer: turn.content,
      });
      set("Approved for reuse");
    } catch (e) {
      set((e as Error).message);
    }
  }
  return status ? (
    <span>{status}</span>
  ) : (
    <button title="Review within two minutes" onClick={approve}>
      Approve for cache
    </button>
  );
}
export default function Playground({
  client,
  alias,
  select,
}: {
  client: Client;
  alias: string;
  select: (v: string) => void;
}) {
  const models = client.info.models,
    model = models[alias];
  const [turns, set] = useState<Turn[]>([]),
    [draft, write] = useState(""),
    [busy, working] = useState(false);
  const [stream, toggle] = useState(true),
    [max, cap] = useState(2048),
    [system, instruct] = useState(""),
    [temp, heat] = useState("");
  const controller = useRef<AbortController | null>(null),
    box = useRef<HTMLTextAreaElement>(null),
    history = useRef<HTMLDivElement>(null),
    stick = useRef(true),
    settings = useRef<HTMLDialogElement>(null);
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => {
    const el = history.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [turns]);
  const last = turns.at(-1);
  const full = turns.length >= 64 && !last?.error;
  async function send(retry = false) {
    if (busy || (!retry && (full || !draft.trim()))) return;
    const clean = last?.error ? turns.slice(0, -2) : turns;
    const messages: Turn[] = retry
      ? turns.slice(0, -1)
      : [...clean, { role: "user", content: draft }];
    const pending: Turn = {
      role: "assistant",
      content: "",
      model: model.model,
    };
    const update = (v: Turn) => set([...messages, v]);
    const ctrl = new AbortController();
    controller.current = ctrl;
    stick.current = true;
    working(true);
    update(pending);
    if (!retry) write("");
    try {
      await complete(
        client.key,
        {
          model: alias,
          messages: [
            ...(system.trim() ? [{ role: "system", content: system }] : []),
            ...messages.map(({ role, content }) => ({ role, content })),
          ],
          stream,
          max_tokens: max,
          ...(stream ? { stream_options: { include_usage: true } } : {}),
          ...(["openai", "openrouter"].includes(model.provider) && temp
            ? { temperature: Number(temp) }
            : {}),
        },
        ctrl.signal,
        (t) => {
          Object.assign(pending, t);
          update(t);
        },
      );
    } catch (e) {
      update({
        ...pending,
        error: ctrl.signal.aborted
          ? "Generation stopped"
          : (e as Error).message,
      });
    } finally {
      working(false);
      controller.current = null;
      setTimeout(() => box.current?.focus(), 0);
    }
  }
  return (
    <div className="play">
      <div className="toolbar row">
        <label className="picker">
          <span className="dot" />
          <select
            aria-label="Model"
            disabled={busy}
            value={alias}
            onChange={(e) => {
              select(e.target.value);
              set([]);
            }}
          >
            {Object.entries(models).map(([a, m]) => (
              <option key={a} value={a}>
                {a} / {m.model}
              </option>
            ))}
          </select>
          <ChevronDown />
        </label>
        <div className="flex">
          <button
            title="Parameters"
            onClick={() => settings.current?.showModal()}
          >
            <SlidersHorizontal />
            <span className="wide">Parameters</span>
          </button>
          <button
            disabled={busy}
            title="New chat"
            onClick={() => {
              set([]);
              write("");
              box.current?.focus();
            }}
          >
            <Plus />
            <span className="wide">New chat</span>
          </button>
        </div>
      </div>
      <div
        className="history"
        ref={history}
        onScroll={(e) => {
          const el = e.currentTarget;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
        }}
      >
        {!turns.length ? (
          <div className="intro">
            <div className="orb">
              <Mark />
            </div>
            <h1>What would you like to test?</h1>
            <p>
              {alias === "demo"
                ? "Demo returns a fixed reply without calling a provider."
                : alias === "auto"
                  ? client.info.live_cache
                    ? "Review a reply, then start a new chat to test reuse."
                    : "Automatic selection · Redis cache is not configured."
                  : "Send a prompt to " +
                    model.provider +
                    " and inspect the response."}
            </p>
            <div className="prompts">
              {prompts.map(([name, text, Icon]) => (
                <button
                  key={name}
                  onClick={() => {
                    write(text);
                    box.current?.focus();
                  }}
                >
                  <div className="row">
                    <Icon />
                    <ArrowUpRight />
                  </div>
                  <strong>{name}</strong>
                  <small>{text}</small>
                </button>
              ))}
            </div>
          </div>
        ) : (
          <div className="thread">
            {turns.map((turn, i) =>
              turn.role === "user" ? (
                <div className="user" key={i}>
                  {turn.content}
                </div>
              ) : (
                <article key={i}>
                  <div className="model">
                    <Mark />
                    {turn.model}
                  </div>
                  {turn.content ? (
                    <Suspense
                      fallback={<div className="raw">{turn.content}</div>}
                    >
                      <Answer text={turn.content} />
                    </Suspense>
                  ) : (
                    !turn.error && (
                      <div className="pulse">Waiting for response…</div>
                    )
                  )}
                  <ErrorBox error={turn.error || ""} />
                  {turn.finish === "length" && (
                    <p className="warning">
                      The model reached the token limit. Increase max tokens and
                      retry, or ask it to continue.
                    </p>
                  )}
                  <div className="meta" title={turn.id}>
                    {turn.elapsed != null && (
                      <>
                        {ms(turn.elapsed)} ·{" "}
                        {turn.usage
                          ? turn.usage.total_tokens + " tokens"
                          : "Usage unavailable"}{" "}
                        · Cache {turn.cache} ·{" "}
                        {turn.route?.replaceAll("_", " ")} · {turn.finish}
                      </>
                    )}
                    {turn.reviewable &&
                      !turn.error &&
                      turn.elapsed != null &&
                      turn.finish === "stop" &&
                      turn.content.length <= 16000 && (
                        <Review key={turn.id} client={client} turn={turn} />
                      )}
                    {turn.content && <CopyText text={turn.content} />}
                    {!busy && i === turns.length - 1 && (
                      <button
                        className="quiet"
                        onClick={() => send(true)}
                        title="Retry"
                      >
                        <RotateCcw />
                        Retry
                      </button>
                    )}
                  </div>
                </article>
              ),
            )}
          </div>
        )}
      </div>
      <div className="bottom">
        <div className="composer">
          <textarea
            ref={box}
            aria-label="Message"
            placeholder="Message the gateway…"
            rows={2}
            maxLength={32000}
            value={draft}
            onChange={(e) => write(e.target.value)}
            onKeyDown={(e) => {
              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing
              ) {
                e.preventDefault();
                send();
              }
            }}
          />
          <div className="row">
            <div className="flex">
              <label className="flex">
                <input
                  disabled={busy}
                  type="checkbox"
                  checked={stream}
                  onChange={() => toggle(!stream)}
                />
                Stream
              </label>
              <span className="divider" />
              {max.toLocaleString()} max tokens
            </div>
            {busy ? (
              <button
                title="Stop"
                className="primary"
                onClick={() => controller.current?.abort()}
              >
                <Square />
              </button>
            ) : (
              <button
                className="primary"
                title="Send"
                disabled={full || !draft.trim()}
                onClick={() => send()}
              >
                <ArrowUp />
              </button>
            )}
          </div>
        </div>
        <small>
          {full
            ? "Start a new chat to continue."
            : "Enter to send · Shift + Enter for a new line"}
        </small>
      </div>
      <dialog ref={settings}>
        <div className="row">
          <h2>Parameters</h2>
          <button title="Close" onClick={() => settings.current?.close()}>
            <X />
          </button>
        </div>
        <label>
          System prompt
          <textarea
            rows={5}
            maxLength={32000}
            value={system}
            placeholder="Optional instructions for the model"
            onChange={(e) => instruct(e.target.value)}
          />
        </label>
        <label>
          Max tokens · {max}
          <input
            type="range"
            min="1"
            max="4096"
            value={max}
            onChange={(e) => cap(+e.target.value)}
          />
        </label>
        {["openai", "openrouter"].includes(model.provider) && (
          <label>
            Temperature
            <select value={temp} onChange={(e) => heat(e.target.value)}>
              <option value="">Provider default</option>
              {Array.from({ length: 11 }, (_, i) => (
                <option key={i}>{(i / 10).toFixed(1)}</option>
              ))}
            </select>
          </label>
        )}
        <p>
          Settings apply to the next request. Switching models starts a new
          conversation.
        </p>
      </dialog>
    </div>
  );
}
