"use client";
import Link from "next/link";
import { useState } from "react";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { useToast } from "@/components/Toast";
import { api, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, say, when } from "@/lib/format";

type Customer = { customer_id: string; name: string };
type Person = { user_id: string; email: string; display_name: string; is_active: boolean; pending: boolean;
                last_seen_at: string | null; roles: string[]; roles_from: string; keycloak_url: string | null;
                keycloak_enabled?: boolean; all_customers: boolean; assigned: Customer[] };
type Users = { people: Person[]; customers: Customer[]; directory: string; directory_problem: string | null };
type Alert = { alert_id: string; source: string; message: string; detail: string | null; created_at: string };

function missing(note: string, extra?: string | null): string | null {
  if (extra) return extra;
  return note.trim().length < 3 ? "Add a note to save." : null;
}

function Customers({ p, all, done }: { p: Person; all: Customer[]; done: () => void }) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set(p.assigned.map((c) => c.customer_id)));
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  if (p.all_customers) {
    return <span>All customers <span className="small muted">(given by the role)</span></span>;
  }
  const label = p.assigned.length ? p.assigned.map((c) => c.name).join(", ") : "None";
  if (!open) {
    return (
      <span>{label} <button className="link" onClick={() => setOpen(true)}>Change</button></span>
    );
  }
  const hint = missing(note);
  async function save() {
    setProblem(null);
    try {
      await api(`/api/admin/users/${p.user_id}/customers`,
                { method: "PUT", body: JSON.stringify({ customer_ids: [...picked], note }) });
      setOpen(false);
      toast(`Customers updated for ${p.display_name}.`);
      done();
    } catch (e) {
      setProblem((e as Error).message);
    }
  }
  return (
    <fieldset className="pick-customers">
      <legend className="visually-hidden">Customers for {p.display_name}</legend>
      <div className="pick-grid">
        {all.map((c) => (
          <label key={c.customer_id} className="check">
            <input type="checkbox" checked={picked.has(c.customer_id)} onChange={(e) => {
              const next = new Set(picked);
              if (e.target.checked) next.add(c.customer_id); else next.delete(c.customer_id);
              setPicked(next);
            }} />
            <span>{c.name}</span>
          </label>
        ))}
      </div>
      <label htmlFor={`cn-${p.user_id}`}>Note for the record</label>
      <input id={`cn-${p.user_id}`} value={note} maxLength={500} onChange={(e) => setNote(e.target.value)}
             placeholder="Why this change" />
      <Problem text={problem} />
      <div className="row">
        <button disabled={!!hint} onClick={save}>Save customers</button>
        <button className="secondary" onClick={() => setOpen(false)}>Cancel</button>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
    </fieldset>
  );
}

function AccessSwitch({ p, self, done }: { p: Person; self: boolean; done: () => void }) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const turningOff = p.is_active;
  if (self && turningOff) return <span className="small muted">Your own access</span>;
  if (!open) {
    return <button className={turningOff ? "link danger-link" : "link"} onClick={() => setOpen(true)}>
      {turningOff ? "Turn off access" : "Turn access back on"}</button>;
  }
  const hint = missing(note);
  return (
    <div className="inline-form">
      <input aria-label={`Reason for ${p.display_name}`} value={note} maxLength={500}
             onChange={(e) => setNote(e.target.value)} placeholder="Reason, e.g. left the company" />
      <div className="row">
        <button className={turningOff ? "danger" : ""} disabled={!!hint} onClick={async () => {
          setProblem(null);
          try {
            await post(`/api/admin/users/${p.user_id}/access`, { active: !turningOff, note });
            setOpen(false);
            toast(turningOff ? `${p.display_name} can no longer use this application.` :
                               `${p.display_name} can use this application again.`);
            done();
          } catch (e) { setProblem((e as Error).message); }
        }}>{turningOff ? "Turn off" : "Turn on"}</button>
        <button className="secondary" onClick={() => setOpen(false)}>Cancel</button>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
      <Problem text={problem} />
    </div>
  );
}

function AddPerson({ all, done }: { all: Customer[]; done: () => void }) {
  const toast = useToast();
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const hint = missing(note, !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email) ? "Add an e-mail address." :
                                name.trim().length < 2 ? "Add a name." : null);
  return (
    <section className="panel" aria-labelledby="add">
      <h2 id="add">Add a person before their first sign-in</h2>
      <p className="small muted">Their role comes from Keycloak. Sales reps see every customer; for other roles,
        choose the customers they work on.</p>
      <div className="two-col">
        <div><label htmlFor="pe">E-mail (as in Keycloak)</label>
          <input id="pe" value={email} onChange={(e) => setEmail(e.target.value)} /></div>
        <div><label htmlFor="pn">Name</label>
          <input id="pn" value={name} onChange={(e) => setName(e.target.value)} /></div>
      </div>
      <p className="small" style={{ fontWeight: 600, margin: "0.75rem 0 0.25rem" }}>Customers</p>
      <div className="pick-grid">
        {all.map((c) => (
          <label key={c.customer_id} className="check">
            <input type="checkbox" checked={picked.has(c.customer_id)} onChange={(e) => {
              const next = new Set(picked);
              if (e.target.checked) next.add(c.customer_id); else next.delete(c.customer_id);
              setPicked(next);
            }} /><span>{c.name}</span>
          </label>
        ))}
      </div>
      <label htmlFor="pnote">Note for the record</label>
      <input id="pnote" value={note} onChange={(e) => setNote(e.target.value)} placeholder="Who asked, and why" />
      <Problem text={problem} />
      <div className="row" style={{ marginTop: "0.75rem" }}>
        <button disabled={!!hint} onClick={async () => {
          setProblem(null);
          try {
            await post("/api/admin/users", { email, name, customer_ids: [...picked], note });
            toast(`${name} added. Their role comes from Keycloak at the first sign-in.`);
            setEmail(""); setName(""); setPicked(new Set()); setNote("");
            done();
          } catch (e) { setProblem((e as Error).message); }
        }}>Add person</button>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
    </section>
  );
}

function Alerts() {
  const { data, reload } = useApi<Alert[]>("/api/admin/alerts");
  const [note, setNote] = useState<Record<string, string>>({});
  if (!data?.length) return null;
  return (
    <section className="notice risk" aria-labelledby="alerts">
      <h2 id="alerts">Needs an admin</h2>
      {data.map((a) => (
        <div key={a.alert_id} className="alert-row">
          <p><strong>{a.message}</strong><br /><span className="small">{a.detail}</span><br />
            <span className="small muted">{when(a.created_at)}</span></p>
          <div className="row">
            <input aria-label="What you did" placeholder="What you did, e.g. restarted Keycloak and reran it"
                   value={note[a.alert_id] ?? ""} onChange={(e) => setNote({ ...note, [a.alert_id]: e.target.value })} />
            <button disabled={(note[a.alert_id] ?? "").trim().length < 3}
                    onClick={async () => { await post(`/api/admin/alerts/${a.alert_id}/acknowledge`,
                                                      { note: note[a.alert_id] }); reload(); }}>Mark handled</button>
          </div>
        </div>
      ))}
    </section>
  );
}

export default function AdminPage() {
  const { roles } = useAuth();
  const { data, error, loading, reload } = useApi<Users>("/api/admin/users");
  const me = useApi<{ email: string }>("/api/me");
  if (!roles.includes("ADMIN")) return <div className="panel"><p>People and access is for admins.</p></div>;
  return (
    <>
      <div className="page-head">
        <div>
          <h1>People and access</h1>
          <p className="muted">Who can use this application and which customers they see. Roles are changed in
            Keycloak; everything changed here goes into the audit log.</p>
        </div>
        <Link href="/admin/review" className="button secondary">Access review</Link>
      </div>
      <Alerts />
      <Problem text={error} />
      {loading && !data ? <Skeleton rows={8} /> : null}
      {data?.directory_problem ? (
        <p className="notice wait">Keycloak could not be read, so roles show as of each person&apos;s last sign-in.
          {" "}{data.directory_problem}</p>
      ) : data && data.directory !== "keycloak" ? (
        <p className="notice wait">The Keycloak directory is not configured (KC_DIRECTORY_CLIENT_SECRET), so roles
          show as of each person&apos;s last sign-in.</p>
      ) : null}
      {data ? (
        <div className="panel table-wrap">
          <table className="cards">
            <thead><tr><th>Person</th><th>Roles</th><th>Customers</th><th>Last sign-in</th><th>Access</th></tr></thead>
            <tbody>
              {data.people.map((p) => (
                <tr key={p.user_id} className={p.is_active ? "" : "muted"}>
                  <td><strong>{p.display_name}</strong><br /><span className="small muted">{p.email}</span></td>
                  <td data-label="Roles" className="wide">{p.roles.length ? p.roles.map(say).join(", ") : <span className="muted">None</span>}
                    {p.keycloak_enabled === false ? <><br /><span className="tag risk">Disabled in Keycloak</span></> : null}
                    <br />{p.keycloak_url
                      ? <a className="small" href={p.keycloak_url} target="_blank" rel="noreferrer">Change in Keycloak</a>
                      : <span className="small muted">{p.pending ? "Not in Keycloak yet" : "As of last sign-in"}</span>}
                  </td>
                  <td data-label="Customers" className="wide"><Customers p={p} all={data.customers} done={reload} /></td>
                  <td data-label="Last sign-in">{p.pending ? <span className="muted">Not yet</span> : p.last_seen_at ? day(p.last_seen_at) : "Unknown"}</td>
                  <td data-label="Access" className="wide">{p.is_active ? "On" : <span className="tag">Off</span>}<br />
                    <AccessSwitch p={p} self={p.email === me.data?.email} done={reload} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {data ? <AddPerson all={data.customers} done={reload} /> : null}
    </>
  );
}
