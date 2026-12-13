"use client";
import { useState } from "react";
import { Problem, useApi } from "@/components/Load";
import { post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, when } from "@/lib/format";

type Candidate = { customer_id: string; name: string };
type Issue = { issue_id: string; kind: "EDI" | "DOCUMENT"; file_name: string; received_at: string | null;
               reason_code: string; reason: string; detail: string | null; partner_name: string | null;
               po_number: string | null; bill_to_duns: string | null; ship_to_duns: string | null;
               candidates: Candidate[]; options: string[]; status: string; decision: string | null;
               decision_customer: string | null; note: string | null; decided_by: string | null;
               decided_at: string | null; created_at: string };

const OPTION_TEXT: Record<string, string> = {
  ASSIGN_CUSTOMER: "File it under a customer",
  RETRY: "Try again",
  RESEND_REQUESTED: "Wait for a resend",
  REJECT: "Reject",
};
const OPTION_HELP: Record<string, string> = {
  ASSIGN_CUSTOMER: "The order is filed under the customer you choose and becomes a case at the next load run.",
  RETRY: "Use after EDPAR, the partner setup or the file was fixed. It is checked again at the next load run.",
  RESEND_REQUESTED: "Keeps it here, marked as waiting, after you asked the partner or Cleo to resend it.",
  REJECT: "Keeps it out of processing. The original stays in the archive.",
};
const STATUS_TEXT: Record<string, string> = {
  OPEN: "Waiting for a decision", DECIDED: "Decided, not carried out yet", WAITING_FOR_RESEND: "Waiting for a resend",
  ASSIGNED: "Filed under a customer", RETRIED: "Sent to be checked again", REJECTED: "Rejected",
};

function Facts({ i }: { i: Issue }) {
  const rows: [string, string | null][] = [
    ["File", i.file_name], ["Trading partner", i.partner_name], ["PO", i.po_number],
    ["Bill-to DUNS", i.bill_to_duns], ["Ship-to DUNS", i.ship_to_duns],
    ["Received", i.received_at ? when(i.received_at) : null],
  ];
  return (
    <dl className="file-facts small">
      {rows.filter(([, v]) => v).map(([k, v]) => (<div key={k}><dt>{k}</dt><dd>{v}</dd></div>))}
    </dl>
  );
}

function Decide({ issue, done }: { issue: Issue; done: (msg: string) => void }) {
  const [choice, setChoice] = useState("");
  const [customer, setCustomer] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const options = issue.status === "WAITING_FOR_RESEND" ? issue.options.filter((o) => o !== "RESEND_REQUESTED")
                                                        : issue.options;
  const hint = !choice ? "Choose what should happen to save." :
    choice === "ASSIGN_CUSTOMER" && !customer ? "Choose a customer to save." :
    note.trim().length < 3 ? "Add a note to save." : null;

  async function submit() {
    setBusy(true);
    setProblem(null);
    try {
      const r = await post<{ message: string }>(`/api/files/issues/${issue.issue_id}/decide`,
        { decision: choice, customer_id: choice === "ASSIGN_CUSTOMER" ? customer : null, note });
      done(r.message);
    } catch (e) {
      setProblem((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <fieldset className="decide-file">
      <legend>What should happen to it?</legend>
      {options.map((o) => (
        <label key={o} className="check">
          <input type="radio" name={`d-${issue.issue_id}`} value={o} checked={choice === o}
                 onChange={() => setChoice(o)} />
          <span><strong>{OPTION_TEXT[o]}</strong><br /><span className="small muted">{OPTION_HELP[o]}</span></span>
        </label>
      ))}
      {choice === "ASSIGN_CUSTOMER" ? (
        <>
          <label htmlFor={`c-${issue.issue_id}`}>Customer</label>
          <select id={`c-${issue.issue_id}`} value={customer} onChange={(e) => setCustomer(e.target.value)}>
            <option value="">Choose one of this partner&apos;s customers</option>
            {issue.candidates.map((c) => <option key={c.customer_id} value={c.customer_id}>{c.name}</option>)}
          </select>
        </>
      ) : null}
      <label htmlFor={`n-${issue.issue_id}`}>Note for the record</label>
      <input id={`n-${issue.issue_id}`} value={note} maxLength={500} onChange={(e) => setNote(e.target.value)}
             placeholder="Why, and anything you asked others to do" />
      <Problem text={problem} />
      <div className="row">
        <button disabled={!!hint || busy} onClick={submit}>{busy ? "Saving…" : "Save decision"}</button>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
    </fieldset>
  );
}

export default function FilesPage() {
  const { roles } = useAuth();
  const [state, setState] = useState("open");
  const { data, error, reload } = useApi<Issue[]>(`/api/files/issues?state=${state}`);
  const [message, setMessage] = useState<string | null>(null);
  const allowed = ["EDI_IT", "ADMIN"].some((r) => roles.includes(r));

  if (!allowed) {
    return <div className="panel"><p>Files are handled by EDI/IT and admins.</p></div>;
  }
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Files to decide</h1>
          <p className="muted">EDI files and documents that could not be placed or read. Nothing here is processed
            or dropped until someone decides. Originals stay in the archive.</p>
        </div>
      </div>
      <div className="filters">
        <select aria-label="Show" value={state} onChange={(e) => { setState(e.target.value); setMessage(null); }}>
          <option value="open">Waiting for a decision</option>
          <option value="done">Decided</option>
        </select>
      </div>
      {message ? <p className="notice" role="status">{message}</p> : null}
      <Problem text={error} />
      {data && data.length === 0 ? (
        <div className="panel"><p className="muted">{state === "open" ? "No files are waiting. Everything that " +
          "arrived was placed." : "No decisions yet."}</p></div>
      ) : null}
      {data?.map((i) => (
        <section key={i.issue_id} className="panel">
          <p className="row">
            <span className={`tag ${i.status === "OPEN" ? "risk" : i.status === "WAITING_FOR_RESEND" ? "wait" : "ok"}`}>
              {STATUS_TEXT[i.status] ?? i.status}</span>
            <span className="small muted">{i.kind === "EDI" ? "EDI file" : "Document"}, raised {day(i.created_at)}</span>
          </p>
          <h2>{i.reason}</h2>
          {i.detail ? <p className="small muted">{i.detail}</p> : null}
          <Facts i={i} />
          {i.status === "OPEN" || i.status === "WAITING_FOR_RESEND" ? (
            <Decide key={`${i.issue_id}-${i.status}`} issue={i} done={(m) => {
              setMessage(m);
              reload();
              window.dispatchEvent(new Event("files-changed"));      // the count in the navigation
            }} />
          ) : (
            <p className="small">
              {OPTION_TEXT[i.decision ?? ""] ?? i.decision}
              {i.decision_customer ? ` (${i.candidates.find((c) => c.customer_id === i.decision_customer)?.name ??
                i.decision_customer})` : ""}
              {i.decided_by ? `, by ${i.decided_by}` : ""}{i.decided_at ? ` on ${day(i.decided_at)}` : ""}.
              {i.note ? <><br /><span className="muted">{i.note}</span></> : null}
            </p>
          )}
        </section>
      ))}
    </>
  );
}
