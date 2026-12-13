"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "@/lib/api";

/** Fetch a path from the API. While it re-fetches (after an action or a filter change) the previous data stays
 *  on screen, so nothing jumps; `refreshing` says a newer answer is on its way. */
export function useApi<T>(path: string | null) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const latest = useRef(0);
  const reload = useCallback(() => {
    if (!path) return;
    const n = ++latest.current;
    setLoading(true);
    api<T>(path)
      .then((d) => { if (n === latest.current) { setData(d); setError(null); } })
      .catch((e: ApiError) => { if (n === latest.current) setError(e.message); })
      .finally(() => { if (n === latest.current) setLoading(false); });
  }, [path]);
  useEffect(reload, [reload]);
  return { data, error, loading, refreshing: loading && data !== null, reload };
}

export function Problem({ text }: { text: string | null }) {
  return text ? <div className="notice risk" role="alert">{text}</div> : null;
}

/** Grey placeholders shaped like the content that is loading. */
export function Skeleton({ rows = 6, kind = "table" }: { rows?: number; kind?: "table" | "panel" }) {
  return (
    <div className={`skeleton ${kind}`} aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }, (_, i) => <span key={i} style={{ width: `${92 - (i % 3) * 14}%` }} />)}
    </div>
  );
}

/** A value that follows `value` once it has stopped changing for `ms` (search boxes). */
export function useDebounced<T>(value: T, ms = 300): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}
