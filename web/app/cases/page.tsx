"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Problem, Skeleton, useApi, useDebounced } from "@/components/Load";
import { Pager, SortHeader, usePaged, useSort } from "@/components/Table";
import { StatusTag } from "@/components/Tags";
import { day, say, usd } from "@/lib/format";

type C = { case_id: string; case_ref: string; customer_name: string; case_type: string; status: string;
           po_number: string; po_date: string | null; requested_ship_date: string | null; amount_at_stake: string;
           priority_score: string | null };

const STAGES = ["", "EARLY_WARNING", "BLOCKED_ORDER", "BILLING_CHECK"];
const STATUSES = ["", "NEW", "AWAITING_HUMAN", "READY_FOR_REVIEW", "APPROVED", "ESCALATED", "SENT", "CLOSED"];
const MAX = 500;

export default function Cases() {
  const router = useRouter();
  const [q, setQ] = useState("");
  const [stage, setStage] = useState("");
  const [status, setStatus] = useState("");
  const query = useDebounced(q.trim());
  const params = new URLSearchParams({ limit: String(MAX), ...(query && { q: query }), ...(stage && { stage }),
                                       ...(status && { status }) });
  const { data, error, loading, refreshing } = useApi<C[]>(`/api/cases?${params}`);
  const { sorted, sort, toggle } = useSort<C>(data, { key: null, dir: "desc" });
  const paged = usePaged(sorted, 25, `${params}|${String(sort.key)}|${sort.dir}`);
  const filtered = !!(query || stage || status);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Cases</h1>
          <p className="muted">One case per customer order and version. Highest priority first: dollars at stake and
            how soon it ships.</p>
        </div>
      </div>
      <div className="filters" role="search">
        <input type="search" aria-label="Search by PO or customer" placeholder="Search PO or customer" value={q}
               onChange={(e) => setQ(e.target.value)} />
        <select aria-label="Stage" value={stage} onChange={(e) => setStage(e.target.value)}>
          {STAGES.map((s) => <option key={s} value={s}>{s ? say(s) : "Every stage"}</option>)}
        </select>
        <select aria-label="Status" value={status} onChange={(e) => setStatus(e.target.value)}>
          {STATUSES.map((s) => <option key={s} value={s}>{s ? say(s) : "Open cases"}</option>)}
        </select>
      </div>
      <Problem text={error} />
      {loading && !data ? <Skeleton rows={8} /> : null}
      {data && data.length === 0 ? (
        <div className="panel"><p className="muted">{filtered ? "No cases match these filters." :
          "No open cases. New ones appear after the next load run."}</p></div>
      ) : null}
      {data && data.length > 0 ? (
        <div className={refreshing ? "refreshing" : undefined}>
          <div className="table-wrap">
            <table className="cards">
              <thead><tr>
                <th>Order</th><th>Customer</th><th className="hide-md">Stage</th><th>Status</th>
                <SortHeader<C> label="Ordered" col="po_date" sort={sort} toggle={toggle} />
                <SortHeader<C> label="Ships" col="requested_ship_date" sort={sort} toggle={toggle} firstDir="asc" />
                <SortHeader<C> label="At stake" col="amount_at_stake" sort={sort} toggle={toggle} num />
              </tr></thead>
              <tbody>
                {paged.items.map((c) => (
                  <tr key={c.case_id} className="row-link" onClick={() => router.push(`/cases/${c.case_id}`)}>
                    <td className="nowrap"><Link href={`/cases/${c.case_id}`} onClick={(e) => e.stopPropagation()}>{c.case_ref}</Link></td>
                    <td data-label="Customer">{c.customer_name}</td>
                    <td data-label="Stage" className="small hide-md">{say(c.case_type)}</td>
                    <td data-label="Status"><StatusTag status={c.status} /></td>
                    <td data-label="Ordered" className="nowrap">{day(c.po_date)}</td>
                    <td data-label="Ships" className="nowrap">{day(c.requested_ship_date)}</td>
                    <td data-label="At stake" className="num">{usd(c.amount_at_stake)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pager {...paged} noun="cases" />
          {data.length === MAX ? <p className="small muted">Showing the {MAX} highest-priority cases. Search or filter
            to find others.</p> : null}
        </div>
      ) : null}
    </>
  );
}
