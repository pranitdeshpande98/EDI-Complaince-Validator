"use client";
import Link from "next/link";
import { useState } from "react";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { useToast } from "@/components/Toast";
import { api, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, say } from "@/lib/format";

type Item = { memory_id: string; customer_id: string; customer_name: string; memory_type: string; content: string;
              status: string; valid_from: string | null; source_case_id: string | null; approved_at: string | null;
              approved_by: string | null };
type Me = { customers: string[]; customer_names: Record<string, string> };

const TYPES: Record<string, string> = { EPISODIC: "Past decision", SEMANTIC: "Fact about the customer",
                                        PROCEDURAL: "Handling rule" };

export default function MemoryPage() {
  const { roles } = useAuth();
  const [status, setStatus] = useState("PROPOSED");
  const { data, error, loading, reload } = useApi<Item[]>(`/api/memory?status=${status}`);
  const toast = useToast();
  const me = useApi<Me>("/api/me");
  const [problem, setProblem] = useState<string | null>(null);
  const [customer, setCustomer] = useState("");
  const [content, setContent] = useState("");
  const canApprove = ["PRICING_MGR", "EDI_IT", "ADMIN"].some((r) => roles.includes(r));

  async function run(fn: () => Promise<unknown>, done?: string) {
    setProblem(null);
    try { await fn(); reload(); if (done) toast(done); } catch (e) { setProblem((e as Error).message); }
  }

  return (
    <>
      <div className="page-head">
        <div>
          <h1>What we learned</h1>
          <p className="muted">Facts and past decisions the analysis may use for the same customer. Nothing is used
            until a pricing manager approves it.</p>
        </div>
      </div>
      <div className="filters">
        <select aria-label="Show" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="PROPOSED">Waiting for approval</option>
          <option value="ACTIVE">In use</option>
          <option value="RETIRED">Retired</option>
        </select>
      </div>
      <Problem text={error ?? problem} />
      {loading && !data ? <Skeleton rows={4} kind="panel" /> : null}
      {data && data.length === 0 ? <div className="panel"><p className="muted">Nothing here yet.</p></div> : null}
      {data?.map((m) => (
        <div key={m.memory_id} className="panel">
          <p className="row"><span className="tag blue">{TYPES[m.memory_type] ?? m.memory_type}</span>
            <strong>{m.customer_name}</strong>
            {m.valid_from ? <span className="small muted">from {day(m.valid_from)}</span> : null}</p>
          <p>{m.content}</p>
          {m.source_case_id ? <p className="small"><Link href={`/cases/${m.source_case_id}`}>Source case</Link></p> : null}
          {m.approved_by ? <p className="small muted">Approved by {m.approved_by} on {day(m.approved_at)}.</p> : null}
          {canApprove ? (
            <div className="row">
              {m.status === "PROPOSED" ? <button onClick={() => run(() => post(`/api/memory/${m.memory_id}/approve`), "Approved. The analysis can use it from now on.")}>
                Approve</button> : null}
              {m.status !== "RETIRED" ? <button className="danger" onClick={() => run(() => post(`/api/memory/${m.memory_id}/retire`), "Retired. The analysis no longer uses it.")}>
                Retire</button> : null}
            </div>
          ) : null}
        </div>
      ))}
      <section className="panel" aria-labelledby="propose">
        <h2 id="propose">Suggest a fact</h2>
        <label htmlFor="cust">Customer</label>
        <select id="cust" value={customer} onChange={(e) => setCustomer(e.target.value)}>
          <option value="">Choose a customer</option>
          {Object.entries(me.data?.customer_names ?? {}).map(([id, nm]) => <option key={id} value={id}>{nm}</option>)}
        </select>
        <label htmlFor="fact">Fact</label>
        <textarea id="fact" value={content} onChange={(e) => setContent(e.target.value)}
          placeholder="Sends promo items priced per each, not per case." />
        <button style={{ marginTop: "0.75rem" }} disabled={!customer || content.trim().length < 10}
          onClick={() => run(async () => {
            await api(`/api/memory?customer_id=${encodeURIComponent(customer)}`,
                      { method: "POST", body: JSON.stringify({ content, memory_type: "SEMANTIC" }) });
            setContent("");
            setStatus("PROPOSED");
          }, "Suggested. A pricing manager approves it before it is used.")}>Suggest</button>
        <p className="small muted">{say("PRICING_MGR")}s approve suggestions before the analysis uses them.</p>
      </section>
    </>
  );
}
