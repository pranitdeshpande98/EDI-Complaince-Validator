"use client";
import Link from "next/link";
import { useState } from "react";
import { Problem, useApi } from "@/components/Load";
import { StatusTag } from "@/components/Tags";
import { post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, usd, when } from "@/lib/format";

type Flag = { case_id: string; case_ref: string; customer_name: string; po_number: string; status: string;
              amount_at_stake: string; requested_ship_date: string | null; billed_usd: string | null };
type Billing = { next_billing_job: string; flags: Flag[] };

export default function BillingPage() {
  const { roles } = useAuth();
  const { data, error, loading, reload } = useApi<Billing>("/api/billing");
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const canClear = roles.includes("AR_ANALYST") || roles.includes("PRICING_MGR");
  const total = data?.flags.reduce((s, f) => s + Number(f.amount_at_stake || 0), 0) ?? 0;

  async function clear(f: Flag) {
    const reason = window.prompt(`Invoice ${f.case_ref} as SAP has it? Say why (kept in the audit log).`);
    if (!reason) return;
    setBusy(f.case_id); setProblem(null);
    try {
      await post(`/api/cases/${f.case_id}/clear-invoice`, { approve: true, reason });
      reload();
    } catch (e) {
      setProblem((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Before billing</h1>
          <p className="muted">Lines SAP is about to invoice above the customer&apos;s price. Customers usually deduct
            these, so check them before the next billing run.</p>
        </div>
      </div>
      {data ? (
        <div className="deadline">
          <div><strong>{when(data.next_billing_job)}</strong><br /><span>next billing run</span></div>
          <div><strong>{usd(total, 0)}</strong><br /><span>at risk on {data.flags.length} orders</span></div>
        </div>
      ) : null}
      <Problem text={error ?? problem} />
      {loading && !data ? <p className="muted">Loading…</p> : null}
      {data && data.flags.length === 0 ? <div className="panel"><p className="muted">Nothing is waiting before the next
        billing run.</p></div> : null}
      {data && data.flags.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Order</th><th>Customer</th><th>Status</th><th>Shipped</th><th className="num">At risk</th><th /></tr></thead>
            <tbody>
              {data.flags.map((f) => (
                <tr key={f.case_id}>
                  <td><Link href={`/cases/${f.case_id}`}>{f.case_ref}</Link></td>
                  <td>{f.customer_name}</td>
                  <td><StatusTag status={f.status} /></td>
                  <td>{day(f.requested_ship_date)}</td>
                  <td className="num">{usd(f.amount_at_stake)}</td>
                  <td className="num">
                    {canClear ? <button className="secondary" disabled={busy === f.case_id} onClick={() => clear(f)}>
                      Invoice as is</button> : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </>
  );
}
