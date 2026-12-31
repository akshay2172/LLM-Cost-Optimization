export type Session = {
  tenant: string;
  app: string;
  admin: boolean;
  ledger: boolean;
  live_cache: boolean;
  small_model: string | null;
  redis: boolean;
  accounting: boolean;
  limits: Record<string, number>;
  models: Record<string, { model: string; provider: string }>;
};
export type Usage = {
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
};
export type Row = {
  at: number;
  alias: string;
  model: string;
  cache: string;
  route: string;
  request_id: string;
  duration_ms: number;
  first_text_ms: number | null;
  outcome: string | null;
  usage: Usage | null;
  attempts: number;
  status: number;
  usd: string | null;
  stream: boolean;
};
export type Client = { key: string; info: Session };
export async function api<T>(
  key: string,
  path: string,
  method = "GET",
  body?: unknown,
): Promise<T> {
  const r = await fetch("/console/" + path, {
    headers: {
      Authorization: "Bearer " + key,
      "Content-Type": "application/json",
    },
    method,
    body: JSON.stringify(body),
  });
  if (!r.ok)
    throw new Error(
      (await r.json()).error?.code?.replaceAll("_", " ") || "Request failed",
    );
  return r.json();
}
export type Turn = {
  role: "user" | "assistant";
  content: string;
  model?: string;
  id?: string;
  usage?: Usage;
  finish?: string;
  cache?: string;
  reviewable?: boolean;
  route?: string;
  error?: string;
  elapsed?: number;
};
export async function complete(
  key: string,
  payload: object,
  signal: AbortSignal,
  update: (t: Turn) => void,
) {
  const start = performance.now();
  const r = await fetch("/v1/chat/completions", {
    method: "POST",
    headers: {
      Authorization: "Bearer " + key,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(payload),
    signal,
  });
  if (!r.ok)
    throw new Error(
      (await r.json()).error?.code?.replaceAll("_", " ") || "Request failed",
    );
  const answer: Turn = {
    role: "assistant",
    content: "",
    id: r.headers.get("X-Request-ID") || "",
    reviewable: r.headers.get("X-Review") === "eligible",
    route: r.headers.get("X-Route") || "",
    cache: r.headers.get("X-Cache") || "",
  };
  let rendered = 0;
  function process(data: string) {
    const chunk = JSON.parse(data);
    if (chunk.error) throw new Error(chunk.error.code.replaceAll("_", " "));
    const choice = chunk.choices?.[0];
    answer.model = chunk.model;
    answer.content += choice?.delta?.content ?? choice?.message?.content ?? "";
    answer.finish = choice?.finish_reason || answer.finish;
    answer.usage = chunk.usage || answer.usage;
    // Limit full Markdown re-renders on fast streams.
    if (performance.now() - rendered >= 65 || answer.finish) {
      update({ ...answer });
      rendered = performance.now();
    }
  }
  if (r.headers.get("content-type")?.includes("text/event-stream")) {
    const reader = r.body!.pipeThrough(new TextDecoderStream()).getReader();
    let pending = "",
      done = false;
    while (!done) {
      const part = await reader.read();
      if (part.done) throw Error("Stream interrupted");
      pending += part.value;
      const lines = pending.split("\n");
      pending = lines.pop()!;
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") {
          done = true;
          break;
        }
        process(data);
      }
    }
  } else process(await r.text());
  if (!answer.finish) throw Error("Response incomplete");
  update({ ...answer, elapsed: Math.round(performance.now() - start) });
}
