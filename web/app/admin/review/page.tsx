"use client";
import Link from "next/link";
import { useState } from "react";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { useToast } from "@/components/Toast";
import { post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, say, when } from "@/lib/format";

type Flag = { code: string; person: string; text: string };
type Row = { user_id: string; name: string; email: string; active: boolean; pending: boolean;
             last_seen_at: string | null; roles: string[]; customers: "all" | string[]; customer_count: number;
             can: Record<string, string> };
type Review = { generated_at: string; period: string; roles_from: string; directory_problem: string | null;
                customers_total: number; people: Row[]; flags: Flag[]; actions: Record<string, string>;
                due: boolean; history: { period: string; flags: number; note: string; confirmed_at: string;
                                         confirmed_by: string }[] };

export default function ReviewPage() {
  const { roles } = useAuth();
  const { data, error, loading, reload } = useApi<Review>("/api/admin/access-review");
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const toast = useToast();
  if (!roles.includes("ADMIN")) return <div className="panel"><p>The access review is for admins.</p></div>;
  const month = data ? new Date(`${data.period}-01T12:00:00`).toLocaleDateString("en-US", { month: "long", year: "numeric" }) : "";
  const hint = note.trim().length < 3 ? "Add a note to confirm." : null;
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Access review{month ? `, ${month}` : ""}</h1>
          <p className="muted">Who can see which customers and approve what. Check the flags, fix what needs
            fixing in Keycloak or on <Link href="/admin">People and access</Link>, then confirm.</p>
        </div>
      </div>
      <Problem text={error} />
      {loading && !data ? <Skeleton rows={8} /> : null}
      {data && data.roles_from !== "keycloak" ? (
        <p className="notice wait">Roles below are as of each person&apos;s last sign-in, not read from Keycloak
          {data.directory_problem ? `: ${data.directory_problem}` : " (the directory is not configured)"}.</p>
      ) : null}
      {data ? (
        <>
          <section className="panel" aria-labelledby="flags">
            <h2 id="flags">{data.flags.length ? `${data.flags.length} to look at` : "Nothing unusual"}</h2>
            {data.flags.length ? (
              <ul className="flags">
                {data.flags.map((f, i) => <li key={i}><strong>{f.person}</strong>: {f.text}</li>)}
              </ul>
            ) : <p className="muted">No dormant accounts, single holders or mixed duties found.</p>}
          </section>
          <div className="panel table-wrap">
            <table className="cards">
              <thead><tr><th>Person</th><th>Roles</th><th>Customers</th><th>Can approve</th><th>Last sign-in</th></tr></thead>
              <tbody>
                {data.people.map((p) => (
                  <tr key={p.user_id} className={p.active ? "" : "muted"}>
                    <td><strong>{p.name}</strong>{p.active ? null : <span className="tag">Off</span>}<br />
                      <span className="small muted">{p.email}</span></td>
                    <td data-label="Roles">{p.roles.map(say).join(", ") || <span className="muted">None</span>}</td>
                    <td data-label="Customers">{p.customers === "all" ? `All ${data.customers_total}` : p.customer_count}</td>
                    <td data-label="Can approve" className="small wide">{Object.keys(p.can).length ? Object.entries(p.can).map(([a, v]) => (
                      <div key={a}>{data.actions[a]}: {v}</div>)) : <span className="muted">Nothing</span>}</td>
                    <td data-label="Last sign-in">{p.pending ? "Not yet" : p.last_seen_at ? day(p.last_seen_at) : "Unknown"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <section className="panel" aria-labelledby="confirm">
            <h2 id="confirm">{data.due ? "Confirm this month's review" : "Confirmed this month"}</h2>
            <label htmlFor="rn">Note for the record</label>
            <input id="rn" value={note} maxLength={500} onChange={(e) => setNote(e.target.value)}
                   placeholder="What you checked and anything you changed" />
            <Problem text={problem} />
            <div className="row" style={{ marginTop: "0.75rem" }}>
              <button disabled={!!hint} onClick={async () => {
                setProblem(null);
                try {
                  const r = await post<{ flags: number }>("/api/admin/access-review/confirm", { note });
                  toast(`Confirmed with ${r.flags} flag${r.flags === 1 ? "" : "s"} noted. The snapshot you reviewed is kept.`);
                  setNote("");
                  reload();
                } catch (e) { setProblem((e as Error).message); }
              }}>Confirm review</button>
              {hint ? <span className="small muted">{hint}</span> : null}
            </div>
            {data.history.length ? (
              <ul className="small muted history-list">
                {data.history.map((h, i) => (
                  <li key={i}>{h.period}: confirmed by {h.confirmed_by} on {when(h.confirmed_at)}, {h.flags} flags. {h.note}</li>
                ))}
              </ul>
            ) : null}
          </section>
        </>
      ) : null}
    </>
  );
}
