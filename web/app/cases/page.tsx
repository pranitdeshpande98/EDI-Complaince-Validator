"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Problem, useApi } from "@/components/Load";
import { StatusTag } from "@/components/Tags";
import { day, say, usd } from "@/lib/format";

type C = { case_id: string; case_ref: string; customer_name: string; case_type: string; status: string;
           po_number: string; po_date: string | null; requested_ship_date: string | null; amount_at_stake: string };

const STAGES = ["", "EARLY_WARNING", "BLOCKED_ORDER", "BILLING_CHECK"];
const STATUSES = ["", "NEW", "AWAITING_HUMAN", "READY_FOR_REVIEW", "APPROVED", "ESCALATED", "SENT", "CLOSED"];

export default function Cases() {
  const router = useRouter();
  const [q, setQ] = useState("");
  const [stage, setStage] = useState("");
  const [status, setStatus] = useState("");
  const params = new URLSearchParams({ limit: "200", ...(q && { q }), ...(stage && { stage }), ...(status && { status }) });
  const { data, error, loading } = useApi<C[]>(`/api/cases?${params}`);
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Cases</h1>
          <p className="muted">One case per customer order and version, highest priority first: dollars at stake and
            how soon it ships.</p>
        </div>
      </div>
      <div className="filters">
        <input aria-label="Search by PO or customer" placeholder="Search PO or customer" value={q}
               onChange={(e) => setQ(e.target.value)} />
        <select aria-label="Stage" value={stage} onChange={(e) => setStage(e.target.value)}>
          {STAGES.map((s) => <option key={s} value={s}>{s ? say(s) : "Every stage"}</option>)}
        </select>
        <select aria-label="Status" value={status} onChange={(e) => setStatus(e.target.value)}>
          {STATUSES.map((s) => <option key={s} value={s}>{s ? say(s) : "Open cases"}</option>)}
        </select>
      </div>
      <Problem text={error} />
      {loading && !data ? <p className="muted">Loading…</p> : null}
      {data && data.length === 0 ? <div className="panel"><p className="muted">No cases match these filters.</p></div> : null}
      {data && data.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Order</th><th>Customer</th><th>Stage</th><th>Status</th><th>Ordered</th><th>Ships</th>
              <th className="num">At stake</th></tr></thead>
            <tbody>
              {data.map((c) => (
                <tr key={c.case_id} className="row-link" onClick={() => router.push(`/cases/${c.case_id}`)}>
                  <td><Link href={`/cases/${c.case_id}`}>{c.case_ref}</Link></td>
                  <td>{c.customer_name}</td>
                  <td className="small">{say(c.case_type)}</td>
                  <td><StatusTag status={c.status} /></td>
                  <td>{day(c.po_date)}</td>
                  <td>{day(c.requested_ship_date)}</td>
                  <td className="num">{usd(c.amount_at_stake)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </>
  );
}
