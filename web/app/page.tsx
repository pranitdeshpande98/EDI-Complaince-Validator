"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Problem, useApi } from "@/components/Load";
import { day, say, usd } from "@/lib/format";

type Q = { question_id: string; case_id: string; trigger: string; question_text: string; required_role: string;
           asked_by: string; case_ref: string; customer_name: string; requested_ship_date: string | null;
           amount_at_stake: string; case_type: string };

export default function Queue() {
  const router = useRouter();
  const { data, error, loading } = useApi<Q[]>("/api/queue");
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Needs your input</h1>
          <p className="muted">Questions only a person can answer, earliest ship date first.</p>
        </div>
      </div>
      <Problem text={error} />
      {loading && !data ? <p className="muted">Loading…</p> : null}
      {data && data.length === 0 ? (
        <div className="panel">
          <h2>Nothing is waiting for you</h2>
          <p className="muted">New questions appear here when an analysis needs a decision. Open
            the <Link href="/cases">case list</Link> to analyse new cases.</p>
        </div>
      ) : null}
      {data && data.length > 0 ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Ships</th><th>Customer</th><th>Order</th><th>Question</th><th>Who answers</th>
              <th className="num">At stake</th></tr></thead>
            <tbody>
              {data.map((q) => (
                <tr key={q.question_id} className="row-link" onClick={() => router.push(`/cases/${q.case_id}`)}>
                  <td>{day(q.requested_ship_date)}</td>
                  <td>{q.customer_name}</td>
                  <td><Link href={`/cases/${q.case_id}`}>{q.case_ref}</Link><div className="small muted">{say(q.case_type)}</div></td>
                  <td><span className={`tag ${q.trigger === "HIGH_AMOUNT" ? "risk" : "wait"}`}>{say(q.trigger)}</span>
                    <div className="small">{q.question_text}</div></td>
                  <td className="small">{say(q.required_role)}</td>
                  <td className="num">{usd(q.amount_at_stake)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </>
  );
}
