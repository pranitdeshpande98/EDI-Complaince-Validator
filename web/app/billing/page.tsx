"use client";
import Link from "next/link";
import { Fragment, useState } from "react";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { Pager, SortHeader, usePaged, useSort } from "@/components/Table";
import { StatusTag } from "@/components/Tags";
import { useToast } from "@/components/Toast";
import { post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { day, usd, when } from "@/lib/format";

type Flag = { case_id: string; case_ref: string; customer_name: string; po_number: string; status: string;
              amount_at_stake: string; requested_ship_date: string | null; billed_usd: string | null };
type Billing = { next_billing_job: string; flags: Flag[] };

/** Invoicing a line as SAP has it is a decision: it needs a reason, kept in the audit log. */
function ClearForm({ f, done, cancel }: { f: Flag; done: () => void; cancel: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const toast = useToast();
  const hint = reason.trim().length < 3 ? "Say why to continue." : null;
  return (
    <div className="inline-decision">
      <label htmlFor={`r-${f.case_id}`}>Why invoice {f.case_ref} as SAP has it?</label>
      <input id={`r-${f.case_id}`} autoFocus value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)}
             placeholder="For example: customer confirmed the new price by phone" />
      <Problem text={problem} />
      <div className="row">
        <button disabled={!!hint || busy} onClick={async () => {
          setBusy(true); setProblem(null);
          try {
            await post(`/api/cases/${f.case_id}/clear-invoice`, { approve: true, reason });
            toast(`${f.case_ref} will be invoiced as SAP has it.`);
            done();
          } catch (e) { setProblem((e as Error).message); } finally { setBusy(false); }
        }}>{busy ? "Saving…" : "Invoice as is"}</button>
        <button className="secondary" onClick={cancel}>Cancel</button>
        {hint ? <span className="small muted">{hint}</span> : null}
      </div>
    </div>
  );
}

export default function BillingPage() {
  const { roles } = useAuth();
  const { data, error, loading, refreshing, reload } = useApi<Billing>("/api/billing");
  const [open, setOpen] = useState<string | null>(null);
  const canClear = roles.includes("AR_ANALYST") || roles.includes("PRICING_MGR");
  const total = data?.flags.reduce((s, f) => s + Number(f.amount_at_stake || 0), 0) ?? 0;
  const { sorted, sort, toggle } = useSort<Flag>(data?.flags ?? null, { key: null, dir: "desc" });
  const paged = usePaged(sorted, 25, `${String(sort.key)}|${sort.dir}`);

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
      <Problem text={error} />
      {loading && !data ? <Skeleton rows={8} /> : null}
      {data && data.flags.length === 0 ? <div className="panel"><p className="muted">Nothing is waiting before the next
        billing run.</p></div> : null}
      {data && data.flags.length > 0 ? (
        <div className={refreshing ? "refreshing" : undefined}>
          <div className="table-wrap">
            <table className="cards">
              <thead><tr><th>Order</th><th>Customer</th><th>Status</th>
                <SortHeader<Flag> label="Shipped" col="requested_ship_date" sort={sort} toggle={toggle} firstDir="asc" />
                <SortHeader<Flag> label="At risk" col="amount_at_stake" sort={sort} toggle={toggle} num />
                <th><span className="visually-hidden">Action</span></th></tr></thead>
              <tbody>
                {paged.items.map((f) => (
                  <Fragment key={f.case_id}>
                    <tr>
                      <td className="nowrap"><Link href={`/cases/${f.case_id}`}>{f.case_ref}</Link></td>
                      <td data-label="Customer">{f.customer_name}</td>
                      <td data-label="Status"><StatusTag status={f.status} /></td>
                      <td data-label="Shipped" className="nowrap">{day(f.requested_ship_date)}</td>
                      <td data-label="At risk" className="num">{usd(f.amount_at_stake)}</td>
                      <td className="num">
                        {canClear && open !== f.case_id ? (
                          <button className="secondary" onClick={() => setOpen(f.case_id)}>Invoice as is</button>
                        ) : null}
                      </td>
                    </tr>
                    {open === f.case_id ? (
                      <tr className="decision-row"><td colSpan={6}>
                        <ClearForm f={f} cancel={() => setOpen(null)} done={() => { setOpen(null); reload(); }} />
                      </td></tr>
                    ) : null}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
          <Pager {...paged} noun="orders" />
        </div>
      ) : null}
    </>
  );
}
