"use client";
import { useEffect, useMemo, useState } from "react";

export type SortDir = "asc" | "desc";

/** Sort rows by a column; clicking the same column again flips the direction. */
export function useSort<T>(rows: T[] | null, initial: { key: keyof T | null; dir: SortDir }) {
  const [sort, setSort] = useState(initial);
  const sorted = useMemo(() => {
    if (!rows || !sort.key) return rows ?? [];
    const k = sort.key;
    const val = (r: T) => {
      const v = r[k] as unknown;
      if (v === null || v === undefined) return null;
      const n = Number(v);
      return typeof v === "number" || (typeof v === "string" && v.trim() !== "" && !Number.isNaN(n) && !/^\d{4}-/.test(v))
        ? n : String(v);
    };
    return [...rows].sort((a, b) => {
      const x = val(a), y = val(b);
      if (x === y) return 0;
      if (x === null) return 1;            // empty values last, both directions
      if (y === null) return -1;
      const c = x < y ? -1 : 1;
      return sort.dir === "asc" ? c : -c;
    });
  }, [rows, sort]);
  const toggle = (key: keyof T, firstDir: SortDir = "desc") =>
    setSort((s) => (s.key === key ? { key, dir: s.dir === "asc" ? "desc" : "asc" } : { key, dir: firstDir }));
  return { sorted, sort, toggle };
}

/** A column header that sorts; screen readers hear the current order. */
export function SortHeader<T>({ label, col, sort, toggle, num, firstDir = "desc" }: {
  label: string; col: keyof T; sort: { key: keyof T | null; dir: SortDir }; toggle: (k: keyof T, d?: SortDir) => void;
  num?: boolean; firstDir?: SortDir }) {
  const active = sort.key === col;
  return (
    <th className={num ? "num" : undefined} aria-sort={active ? (sort.dir === "asc" ? "ascending" : "descending") : "none"}>
      <button className="sort" onClick={() => toggle(col, firstDir)}>
        {label}<span className="sort-mark" aria-hidden="true">{active ? (sort.dir === "asc" ? "↑" : "↓") : "↕"}</span>
      </button>
    </th>
  );
}

/** Show rows a page at a time; going back to page 1 when the list changes. */
export function usePaged<T>(rows: T[], size = 25, resetKey = "") {
  const [page, setPage] = useState(0);
  useEffect(() => setPage(0), [resetKey]);
  const pages = Math.max(1, Math.ceil(rows.length / size));
  const p = Math.min(page, pages - 1);
  return { items: rows.slice(p * size, p * size + size), page: p, pages, setPage, from: rows.length ? p * size + 1 : 0,
           to: Math.min(rows.length, (p + 1) * size), total: rows.length };
}

export function Pager({ page, pages, setPage, from, to, total, noun }: {
  page: number; pages: number; setPage: (p: number) => void; from: number; to: number; total: number; noun: string }) {
  if (total === 0) return null;
  return (
    <nav className="pager" aria-label={`${noun} pages`}>
      <span className="small muted">Showing {from}–{to} of {total.toLocaleString("en-US")} {noun}</span>
      {pages > 1 ? (
        <span className="pager-buttons">
          <button className="secondary" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</button>
          <span className="small">Page {page + 1} of {pages}</span>
          <button className="secondary" disabled={page >= pages - 1} onClick={() => setPage(page + 1)}>Next</button>
        </span>
      ) : null}
    </nav>
  );
}
