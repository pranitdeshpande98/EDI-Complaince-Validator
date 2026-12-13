"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { api } from "@/lib/api";
import { AuthProvider, useAuth } from "@/lib/auth";
import { say } from "@/lib/format";

export function Shell({ children }: { children: ReactNode }) {
  return (
    <AuthProvider>
      <Gate>{children}</Gate>
    </AuthProvider>
  );
}

function Gate({ children }: { children: ReactNode }) {
  const { user, ready, login } = useAuth();
  const path = usePathname();
  if (path === "/callback") return <>{children}</>;
  if (!ready) return <div className="center muted">Loading…</div>;
  if (!user) {
    return (
      <div className="center">
        <div className="panel login">
          <h1>EDI price review</h1>
          <p className="muted">
            Orders and invoices where the customer&apos;s EDI price differs from our price sheet, with the
            evidence and a suggested next step. You decide what happens.
          </p>
          <button onClick={login}>Sign in</button>
        </div>
      </div>
    );
  }
  return <Frame>{children}</Frame>;
}

type Me = { name: string; email: string; roles: string[]; customers: string[]; all_customers?: boolean };

function Frame({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
  const path = usePathname();
  const [me, setMe] = useState<Me | null>(null);
  const [waiting, setWaiting] = useState<number | null>(null);
  const [files, setFiles] = useState<number | null>(null);
  const handlesFiles = !!me?.roles.some((r) => r === "EDI_IT" || r === "ADMIN");
  useEffect(() => {
    api<Me>("/api/me").then(setMe).catch(() => setMe(null));
    api<unknown[]>("/api/queue").then((q) => setWaiting(q.length)).catch(() => setWaiting(null));
  }, [path]);
  useEffect(() => {
    if (!handlesFiles) return;
    const count = () => api<{ status: string }[]>("/api/files/issues?state=open")
      .then((f) => setFiles(f.filter((x) => x.status === "OPEN").length)).catch(() => setFiles(null));
    count();
    window.addEventListener("files-changed", count);
    return () => window.removeEventListener("files-changed", count);
  }, [path, handlesFiles]);
  const links: [string, string, number | null][] = [
    ["/", "Needs your input", waiting], ["/cases", "Cases", null], ["/billing", "Before billing", null],
    ["/memory", "What we learned", null], ...(handlesFiles ? [["/files", "Files to decide", files] as
      [string, string, number | null]] : []),
    ...(me?.roles.includes("ADMIN") ? [["/admin", "People and access", null] as [string, string, number | null]] : []),
  ];
  const current = (href: string) => (href === "/" ? path === "/" : path.startsWith(href));
  return (
    <div className="shell">
      <nav className="nav" aria-label="Main">
        <div className="brand">EDI price review<span>Orders, blocks and invoices</span></div>
        {links.map(([href, text, n]) => (
          <Link key={href} href={href} aria-current={current(href) ? "page" : undefined}>
            {text}
            {n ? <span className="count">{n}</span> : null}
          </Link>
        ))}
        <div className="who">
          <strong>{me?.name ?? "…"}</strong>
          {me ? <div>{me.roles.map(say).join(", ")}</div> : null}
          {me ? <div>{me.all_customers ? "All customers" : `${me.customers.length} ${me.customers.length === 1 ?
            "customer" : "customers"}`}</div> : null}
          <div><button className="link" onClick={logout}>Sign out</button></div>
        </div>
      </nav>
      <main>{children}</main>
    </div>
  );
}
