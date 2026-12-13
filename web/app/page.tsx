"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Problem, Skeleton, useApi } from "@/components/Load";
import { Pager, usePaged } from "@/components/Table";
import { day, say, usd } from "@/lib/format";

type Q = { question_id: string; case_id: string; trigger: string; question_text: string; required_role: string;
           asked_by: string; case_ref: string; customer_name: string; requested_ship_date: string | null;
           amount_at_stake: string; case_type: string };

export default function Queue() {
  const router = useRouter();
  const { data, error, loading } = useApi<Q[]>("/api/queue");
  const paged = usePaged(data ?? [], 25);
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Needs your input</h1>
          <p className="muted">Questions only a person can answer, earliest ship date first.</p>
        </div>
      </div>
      <Problem text={error} />
      {loading && !data ? <Skeleton rows={6} /> : null}
      {data && data.length === 0 ? (
        <div className="panel">
          <h2>Nothing is waiting for you</h2>
          <p className="muted">New questions appear here when an analysis needs a decision. Open
            the <Link href="/cases">case list</Link> to analyse new cases.</p>
        </div>
      ) : null}
      {data && data.length > 0 ? (
        <div className="table-wrap">
          <table className="cards">
            <thead><tr><th>Order</th><th>Ships</th><th>Customer</th><th>Question</th><th>Who answers</th>
              <th className="num">At stake</th></tr></thead>
            <tbody>
              {paged.items.map((q) => (
                <tr key={q.question_id} className="row-link" onClick={() => router.push(`/cases/${q.case_id}`)}>
                  <td><Link href={`/cases/${q.case_id}`} onClick={(e) => e.stopPropagation()}>{q.case_ref}</Link>
                    <div className="small muted">{say(q.case_type)}</div></td>
                  <td data-label="Ships" className="nowrap">{day(q.requested_ship_date)}</td>
                  <td data-label="Customer">{q.customer_name}</td>
                  <td data-label="Question" className="wide"><span className={`tag ${q.trigger === "HIGH_AMOUNT" ? "risk" : "wait"}`}>
                    {say(q.trigger)}</span><div className="small">{q.question_text}</div></td>
                  <td data-label="Who answers" className="small">{say(q.required_role)}</td>
                  <td data-label="At stake" className="num">{usd(q.amount_at_stake)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {data && data.length > 0 ? <Pager {...paged} noun="questions" /> : null}
    </>
  );
}
