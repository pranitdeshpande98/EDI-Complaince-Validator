"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { useToast } from "@/components/Toast";
import { CaseChat } from "@/components/CaseChat";
import { PriceLadder } from "@/components/PriceLadder";
import { StatusTag } from "@/components/Tags";
import { patch, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, say, usd, when, plain } from "@/lib/format";

type Line = { case_line_id: string; line_no: number; material: string; description: string | null; qty: string; uom: string;
              expected_net: string | null; customer_net: string | null; sap_net: string | null; amount_at_stake: string };
type Evidence = { doc_type: string; title: string; text: string | null; effective_from: string | null;
                  effective_to: string | null };
type Diagnosis = { diagnosis_id: string; categories: string[]; explanation: string; recommended_action: string;
                   confidence: string; status: string; verdict: string | null; evidence: Evidence[]; created_at: string };
type Question = { question_id: string; trigger: string; question_text: string; options: string[]; required_role: string;
                  status: string; asked_by: string; choice: string | null; note: string | null; answered_by: string | null };
type Draft = { draft_id: string; template_id: string; subject: string; body: string; status: string;
               policy_checks: { name: string; passed: boolean; detail: string | null }[];
               left_out: { text: string; reasons: string[] }[]; created_at: string };
type Detail = {
  case: { case_id: string; case_ref: string; customer_name: string; case_type: string; status: string; po_number: string;
          po_version: number; po_date: string | null; requested_ship_date: string | null; amount_at_stake: string };
  lines: Line[]; diagnoses: Diagnosis[]; questions: Question[]; drafts: Draft[];
  decisions: { decision: string; recommended_action: string | null; reason: string | null; display_name: string;
               decided_at: string }[];
  history: { from_status: string | null; to_status: string; actor_type: string; actor_id: string; reason: string | null;
             actor_name?: string | null;
             at: string }[];
  two_person_usd: string;
};

/** Document passages are markdown: show them as plain lines (tables become one row per line). */
function passage(text: string): string {
  return text
    .replace(/^\[[^\]]*\]\s*/, "")                     // chunk prefix: [Doc title]
    .replace(/^#+\s.*$/gm, "")                           // headings repeat the title
    .replace(/\*\*/g, "")
    .replace(/\|\s*:?-{3,}:?\s*(?=\|)/g, "")          // table rule rows
    .replace(/\|\s*\|/g, "\n")                        // row boundaries
    .replace(/^\s*\|\s*|\s*\|\s*$/gm, "")
    .replace(/\s*\|\s*/g, ", ")
    .replace(/\n{2,}/g, "\n")
    .trim();
}

/** One history entry in plain words: the status it reached, who did it, and why. */
function historyLine(h: Detail["history"][number]): { status: string; who: string } {
  const who = h.actor_type === "USER" ? (h.actor_name ?? h.actor_id) : h.actor_type === "AGENT" ? "The analysis"
    : "The system";
  const stage = h.reason?.match(/^stage (\w+) -> (\w+)$/);
  if (stage) return { status: say(stage[2]), who: `${who}, moved on from ${say(stage[1]).toLowerCase()}` };
  const why = h.reason ? plain(h.reason).replace(/^[A-Z_]+$/, (code) => say(code).toLowerCase()) : "";
  return { status: say(h.to_status), who: why ? `${who}, ${why}` : who };
}

const CHECK_WORDS: Record<string, string> = {
  recipient_approved: "Goes to an approved contact", template_used: "Uses an approved template",
  numbers_in_text_match_tools: "Every number comes from the approved case", no_cost_leak: "No cost or internal wording",
  no_unauthorized_commitment: "No credit or refund promises", no_cross_customer: "No other customers or addresses",
  schema_valid: "Partner rules", numbers_match_tools: "Amounts match the case",
};

export default function CasePage() {
  const { id } = useParams<{ id: string }>();
  const { data, error, reload } = useApi<Detail>(`/api/cases/${id}`);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const toast = useToast();

  async function act(fn: () => Promise<unknown>, done?: (r: any) => string | null) {
    setBusy(true); setProblem(null);
    try {
      const r = await fn();
      const msg = done ? done(r) : null;
      if (msg) toast(msg);
      reload();
    } catch (e) {
      setProblem((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!data) return error ? <Problem text={error} /> : <Skeleton rows={10} kind="panel" />;
  const c = data.case;
  const diag = data.diagnoses[0];
  const open = data.questions.filter((q) => q.status === "OPEN");
  return (
    <>
      <p className="small"><Link href="/cases">Cases</Link></p>
      <div className="page-head">
        <div>
          <h1>{c.customer_name}: PO {c.po_number}{c.po_version > 1 ? ` (version ${c.po_version})` : ""}</h1>
          <p className="muted">{say(c.case_type)} <StatusTag status={c.status} /></p>
        </div>
      </div>
      <div className="facts">
        <div><span>At stake</span><strong>{usd(c.amount_at_stake)}</strong></div>
        <div><span>Ships</span><strong>{day(c.requested_ship_date)}</strong></div>
        <div><span>Ordered</span><strong>{day(c.po_date)}</strong></div>
        <div><span>Lines in question</span><strong>{data.lines.length}</strong></div>
      </div>
      <Problem text={problem} />
      <div className="case-grid">
        <div>
          <section className="panel" aria-labelledby="prices">
            <h2 id="prices">Customer price against ours</h2>
            {data.lines.map((l) => <PriceLadder key={l.case_line_id} line={l} />)}
          </section>
          {diag ? (
            <section className="panel" aria-labelledby="why">
              <h2 id="why">Why the prices differ</h2>
              <p className="row">
                {diag.categories.map((k) => <span key={k} className="tag blue">{say(k)}</span>)}
                <span className="small muted">confidence {Math.round(Number(diag.confidence) * 100)}%</span>
                {diag.verdict ? <span className={`tag ${diag.verdict === "PASS" ? "ok" : "wait"}`}>
                  {diag.verdict === "PASS" ? "Checked" : "Check failed"}</span> : null}
              </p>
              <p>{plain(diag.explanation)}</p>
              <p className="small"><strong>Suggested next step:</strong> {say(diag.recommended_action)}. You decide.</p>
              {diag.evidence.length ? <h3>Evidence</h3> : null}
              {diag.evidence.map((e, i) => (
                <div key={i} className="evidence">
                  <strong>{e.title}</strong>
                  {e.effective_from ? <span className="muted"> from {day(e.effective_from)}
                    {e.effective_to ? ` to ${day(e.effective_to)}` : ""}</span> : null}
                  {e.text ? <div className="passage">{passage(e.text)}</div> : null}
                </div>
              ))}
            </section>
          ) : null}
          <CaseChat caseId={c.case_id} />
          <section className="panel" aria-labelledby="history">
            <h2 id="history">History</h2>
            <ol className="timeline">
              {data.history.map((h, i) => {
                const l = historyLine(h);
                return (
                  <li key={i}>
                    <span className="muted">{when(h.at)}</span>
                    <strong>{l.status}</strong>
                    <span className="muted">{l.who}</span>
                  </li>
                );
              })}
            </ol>
          </section>
        </div>
        <aside className="panel" aria-labelledby="steps">
          <h2 id="steps">Decide</h2>
          <Steps data={data} diag={diag} open={open} busy={busy} act={act} />
        </aside>
      </div>
    </>
  );
}

function Steps({ data, diag, open, busy, act }: {
  data: Detail; diag?: Diagnosis; open: Question[]; busy: boolean;
  act: (fn: () => Promise<unknown>, done?: (r: any) => string | null) => void;
}) {
  const { roles } = useAuth();
  const c = data.case;
  const approved = diag?.status === "APPROVED";
  const draft = data.drafts.find((d) => d.status !== "REJECTED");
  const sent = c.status === "SENT" || data.drafts.some((d) => d.status === "SENT");
  const closed = c.status === "CLOSED";
  const can = (...r: string[]) => r.some((x) => roles.includes(x));
  const state = (done: boolean, current: boolean) => (done ? "done" : current ? "current" : "");
  const analysed = Boolean(diag);
  return (
    <ol className="steps">
      <li className={state(analysed, !analysed)}>
        <h3>Analyse</h3>
        {analysed ? <p className="small muted">Done {when(diag!.created_at)}.</p> : (
          <>
            <p className="small muted">The agent checks the price sheet, deals, tariff notices and the order, and
              explains the difference.</p>
            <button disabled={busy || c.status === "ESCALATED"} onClick={() => act(
              () => post(`/api/cases/${c.case_id}/analyze`),
              (r) => r.status === "AWAITING_HUMAN" ? "The analysis has a question for you." : "Analysis finished.")}>
              {busy ? "Analysing…" : "Analyse this case"}
            </button>
          </>
        )}
      </li>
      <li className={state(analysed && open.length === 0, open.length > 0)}>
        <h3>Answer questions</h3>
        {open.length === 0 ? <p className="small muted">{analysed ? "Nothing open." : "Questions appear here."}</p> : null}
        {open.map((q) => <Answer key={q.question_id} q={q} busy={busy} act={act} allowed={can(q.required_role, "PRICING_MGR")} />)}
        {data.questions.filter((q) => q.status === "ANSWERED").map((q) => (
          <p key={q.question_id} className="small muted">{q.question_text} Answered “{q.choice}” by {q.answered_by}.</p>
        ))}
      </li>
      <li className={state(approved, analysed && open.length === 0 && !approved && !closed && !sent)}>
        <h3>Approve the conclusion</h3>
        {approved ? <p className="small muted">Approved.</p> : closed || sent ? (
          <p className="small muted">Not needed: the case is {closed ? "closed" : "done"}.</p>
        ) : (
          <>
            <p className="small muted">Agree the cause and the right price. Over {usd(data.two_person_usd, 0)} two people
              must approve.</p>
            <div className="row">
              <button disabled={busy || !analysed || open.length > 0 || !can("SALES_REP", "PRICING_MGR", "AR_ANALYST")}
                onClick={() => act(() => post(`/api/cases/${c.case_id}/conclusion`, { approve: true }),
                  (r) => r.status === "WAITING_FOR_SECOND_APPROVER" ? "Recorded. A second approver must also approve." : "Conclusion approved.")}>
                Approve conclusion
              </button>
            </div>
          </>
        )}
      </li>
      <li className={state(data.decisions.length > 0 || closed, approved && data.decisions.length === 0)}>
        <h3>Choose what to do</h3>
        {data.decisions.map((d, i) => (
          <p key={i} className="small muted">{d.display_name} chose “{say(d.decision)}”
            {d.recommended_action && d.recommended_action !== d.decision ? ` (suggested: ${say(d.recommended_action)})` : ""}
            {d.reason ? `: ${d.reason}` : ""}.</p>
        ))}
        {!closed && !sent && data.decisions.length === 0 ? (
          <Decide caseId={c.case_id} approved={approved} busy={busy} act={act} />) : null}
      </li>
      <li className={state(sent, Boolean(draft) && !sent)}>
        <h3>Review and send the email</h3>
        {sent ? <p className="small muted">Sent to the customer&apos;s approved buyer.</p> : null}
        {!draft && !sent ? <p className="small muted">A draft appears here if you choose to contact the customer.
          Nothing is sent without your click.</p> : null}
        {draft && !sent ? <DraftView d={draft} busy={busy} act={act} canSend={can("SALES_REP", "PRICING_MGR")} /> : null}
      </li>
    </ol>
  );
}

function Answer({ q, busy, act, allowed }: { q: Question; busy: boolean; allowed: boolean;
                                            act: (fn: () => Promise<unknown>, done?: (r: any) => string | null) => void }) {
  const [note, setNote] = useState("");
  const options = q.options.length ? q.options : ["Done"];
  return (
    <div className="notice wait">
      <p className="small"><strong>{say(q.trigger)}.</strong> {q.question_text}</p>
      {!allowed ? <p className="small">A {say(q.required_role).toLowerCase()} answers this one.</p> : (
        <>
          <label htmlFor={`note-${q.question_id}`}>Note (optional)</label>
          <textarea id={`note-${q.question_id}`} value={note} onChange={(e) => setNote(e.target.value)} />
          <div className="row" style={{ marginTop: "0.5rem" }}>
            {options.map((o) => (
              <button key={o} className={o === options[0] ? "" : "secondary"} disabled={busy}
                onClick={() => act(() => post(`/api/questions/${q.question_id}/answer`, { choice: o, note: note || null }),
                  () => "Answer saved. The case continued from where it paused.")}>{o}</button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

function Decide({ caseId, approved, busy, act }: { caseId: string; approved: boolean; busy: boolean;
                                                   act: (fn: () => Promise<unknown>, done?: (r: any) => string | null) => void }) {
  const [decision, setDecision] = useState("CONTACT_CUSTOMER");
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const [remember, setRemember] = useState(false);
  const contact = decision === "CONTACT_CUSTOMER";
  return (
    <div>
      <label htmlFor="decision">Decision</label>
      <select id="decision" value={decision} onChange={(e) => setDecision(e.target.value)}>
        {["CONTACT_CUSTOMER", "RELEASE_AS_IS", "FIX_PRICE_SHEET", "FIX_CLEO_MAP", "REPRICE_ORDER", "NO_ACTION"].map((d) =>
          <option key={d} value={d}>{say(d)}</option>)}
      </select>
      {contact ? (
        <>
          <label htmlFor="note">What the customer should hear</label>
          <textarea id="note" value={note} onChange={(e) => setNote(e.target.value)}
            placeholder="Our price includes the tariff surcharge from our July notice." />
          <p className="small muted">The draft uses only approved facts. Anything an email cannot say, such as a credit
            offer, is left out and listed for you.</p>
        </>
      ) : null}
      <label htmlFor="reason">Why (optional)</label>
      <input id="reason" value={reason} onChange={(e) => setReason(e.target.value)} />
      <label className="check">
        <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
        Suggest remembering this for future cases (a pricing manager approves it)
      </label>
      <button style={{ marginTop: "0.75rem" }} disabled={busy || (contact && !approved)}
        onClick={() => act(() => post(`/api/cases/${caseId}/decision`, {
          decision, reason: reason || null, note_for_customer: contact ? note || null : null, remember }),
          (r) => contact ? (r.draft_id ? "Draft ready below. Review it before sending." : r.detail) : "Decision recorded.")}>
        {contact ? "Draft the email" : "Record decision"}
      </button>
      {contact && !approved ? <p className="small muted">Approve the conclusion first.</p> : null}
    </div>
  );
}

function DraftView({ d, busy, act, canSend }: { d: Draft; busy: boolean; canSend: boolean;
                                               act: (fn: () => Promise<unknown>, done?: (r: any) => string | null) => void }) {
  const [editing, setEditing] = useState(false);
  const [subject, setSubject] = useState(d.subject);
  const [body, setBody] = useState(d.body);
  const passes = d.status === "PASSED_JUDGE";
  return (
    <div>
      {d.left_out.length ? (
        <div className="notice wait">
          <p className="small"><strong>Left out of your note</strong></p>
          {d.left_out.map((x, i) => <p key={i} className="small">“{x.text}”: {x.reasons.join("; ")}.</p>)}
        </div>
      ) : null}
      {editing ? (
        <>
          <label htmlFor="subject">Subject</label>
          <input id="subject" value={subject} onChange={(e) => setSubject(e.target.value)} />
          <label htmlFor="body">Email</label>
          <textarea id="body" style={{ minHeight: "16rem" }} value={body} onChange={(e) => setBody(e.target.value)} />
          <div className="row" style={{ marginTop: "0.5rem" }}>
            <button disabled={busy} onClick={() => act(() => patch(`/api/drafts/${d.draft_id}`, { subject, body }),
              () => "Saved. The checks ran again on your version.")}>Save changes</button>
            <button className="secondary" onClick={() => setEditing(false)}>Cancel</button>
          </div>
        </>
      ) : (
        <>
          <p className="small"><strong>{d.subject}</strong></p>
          <div className="draft">{d.body}</div>
        </>
      )}
      <ul className="checks">
        {d.policy_checks.map((ch) => (
          <li key={ch.name} className={ch.passed ? "" : "fail"}>{CHECK_WORDS[ch.name] ?? ch.name}
            {ch.passed ? "" : `: ${ch.detail}`}</li>
        ))}
      </ul>
      {!editing ? (
        <div className="row">
          <button disabled={busy || !passes || !canSend}
            onClick={() => act(() => post(`/api/drafts/${d.draft_id}/send`), () => "Email sent.")}>Send email</button>
          <button className="secondary" disabled={busy} onClick={() => setEditing(true)}>Edit</button>
        </div>
      ) : null}
      {!passes ? <p className="small muted">Fix the failed checks before sending.</p> : null}
    </div>
  );
}
