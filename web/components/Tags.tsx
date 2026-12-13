import { say } from "@/lib/format";

const TONE: Record<string, string> = {
  AWAITING_HUMAN: "wait", ESCALATED: "wait", ERROR: "risk", WAITING_FOR_LLM: "risk", READY_FOR_REVIEW: "blue",
  APPROVED: "ok", SENT: "ok", CLOSED: "",
};

export function StatusTag({ status }: { status: string }) {
  return <span className={`tag ${TONE[status] ?? ""}`}>{say(status)}</span>;
}
