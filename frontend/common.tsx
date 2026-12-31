import { useState, useEffect, type ReactNode } from "react";
import { Copy, Check, AlertCircle } from "lucide-react";
import { api } from "./client";
export function Mark() {
  return (
    <svg width="35" height="35" viewBox="0 0 40 40" fill="none" aria-hidden>
      <path fill="#b4a1ff" d="M2 24 16 3h10L12 24z" />
      <path fill="#916fff" d="M9 37 31 4l6 8-17 25z" />
      <path fill="#d3c9ff" d="M25 37 35 22l5 8-5 7z" />
    </svg>
  );
}
export function Brand() {
  return (
    <div className="brand">
      <Mark />
      Relay
    </div>
  );
}
export function CopyText({ text, label }: { text: string; label?: string }) {
  const [msg, set] = useState("");
  return (
    <button
      className="quiet"
      title="Copy"
      aria-label={label || "Copy"}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          set("Copied");
        } catch {
          set("Select and copy manually");
        }
        setTimeout(() => set(""), 1800);
      }}
    >
      {msg ? <Check /> : <Copy />}
      {msg || label}
    </button>
  );
}
export function ErrorBox({ error }: { error: string }) {
  return error ? (
    <p role="alert">
      <AlertCircle />
      {error}
    </p>
  ) : null;
}
export function Panel({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section>
      <h3>{title}</h3>
      {children}
    </section>
  );
}
export function useData<T>(key: string, path: string, interval = 0) {
  const [value, set] = useState<T>();
  const [error, fail] = useState("");
  const [revision, bump] = useState(0);
  useEffect(() => {
    if (!path) return;
    let active = true;
    function load() {
      api<T>(key, path)
        .then((v) => {
          if (active) {
            set(v);
            fail("");
          }
        })
        .catch((e) => {
          if (active) fail(e.message);
        });
    }
    load();
    const timer = interval ? setInterval(load, interval) : undefined;
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [key, path, revision, interval]);
  return { value, error, refresh: () => bump((n) => n + 1) };
}
export const money = (x: string | number | null) =>
  x == null
    ? "—"
    : "$" +
      Number(x).toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 9,
      });
export const ms = (n: number | null) =>
  n == null
    ? "—"
    : n < 1000
      ? Math.round(n) + " ms"
      : (n / 1000).toFixed(2) + " s";
