"use client";
import { useState } from "react";
import { Problem, useApi } from "@/components/Load";
import { post } from "@/lib/api";
import { day, plain, when } from "@/lib/format";

type Source = { title: string; effective_from: string | null; effective_to: string | null };
type Message = { message_id: string; role: "USER" | "ASSISTANT"; content: string; numbers_ok: boolean | null;
                 sources: Source[]; created_at: string; display_name: string };

const STARTERS = ["Why is their price different from ours?", "Which document supports this, and for which dates?",
                  "What has happened on this case so far?"];

/** Questions about this one case. The answers only read; every step that changes something stays under Decide. */
export function CaseChat({ caseId }: { caseId: string }) {
  const { data, error, reload } = useApi<Message[]>(`/api/cases/${caseId}/chat`);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function ask(q: string) {
    const text = q.trim();
    if (text.length < 2 || busy) return;
    setBusy(true);
    setProblem(null);
    try {
      await post(`/api/cases/${caseId}/chat`, { question: text });
      setQuestion("");
      reload();
    } catch (e) {
      setProblem((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const messages = data ?? [];
  return (
    <section className="panel chat" aria-labelledby="ask">
      <h2 id="ask">Ask about this case</h2>
      <Problem text={error ?? problem} />
      {messages.length === 0 && !busy ? (
        <div className="row" aria-label="Suggested questions">
          {STARTERS.map((s) => (
            <button key={s} type="button" className="secondary small-button" onClick={() => ask(s)}>{s}</button>
          ))}
        </div>
      ) : null}
      <ol className="thread">
        {messages.map((m) => m.role === "USER" ? (
          <li key={m.message_id} className="q">
            <span className="small muted">{m.display_name}, {when(m.created_at)}</span>
            <p>{m.content}</p>
          </li>
        ) : (
          <li key={m.message_id} className={`a${m.numbers_ok === false ? " unsure" : ""}`}>
            <p>{plain(m.content)}</p>
            {m.sources.length ? (
              <ul className="sources small muted">
                {m.sources.map((s, i) => (
                  <li key={i}>From {s.title}{s.effective_from ? `, ${day(s.effective_from)}` : ""}
                    {s.effective_to ? ` to ${day(s.effective_to)}` : ""}</li>
                ))}
              </ul>
            ) : null}
          </li>
        ))}
        {busy ? <li className="a pending" aria-live="polite"><p className="muted">Reading the case…</p></li> : null}
      </ol>
      <form onSubmit={(e) => { e.preventDefault(); ask(question); }}>
        <label htmlFor="chat-q" className="visually-hidden">Your question</label>
        <div className="ask-row">
          <input id="chat-q" value={question} maxLength={500} placeholder="Ask about prices, documents or history"
                 onChange={(e) => setQuestion(e.target.value)} disabled={busy} />
          <button type="submit" disabled={busy || question.trim().length < 2}>Ask</button>
        </div>
      </form>
      <p className="small muted">Answers use only this case's records and documents. Nothing is changed or sent from
        here.</p>
    </section>
  );
}
