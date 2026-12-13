import { usd } from "@/lib/format";

type Line = { line_no: number; material: string; description?: string | null; qty: string; uom: string;
              expected_net: string | null; customer_net: string | null; sap_net: string | null; amount_at_stake: string };

/** One order line: the customer's price and ours on a scale zoomed to the gap, so cents are visible. */
export function PriceLadder({ line }: { line: Line }) {
  const theirs = line.customer_net === null ? null : Number(line.customer_net);
  const ours = line.expected_net === null ? null : Number(line.expected_net);
  const sap = line.sap_net === null ? null : Number(line.sap_net);
  const name = line.description ? `${line.description} (${line.material})` : line.material;
  const head = (
    <div className="ladder-head">
      <h3>Line {line.line_no}: {name}</h3>
      <span className="small muted">{Number(line.qty)} {line.uom}, {usd(line.amount_at_stake)} at stake</span>
    </div>
  );
  if (theirs === null || ours === null) {
    return <div className="ladder-line">{head}<p className="small muted">The order carried no comparable price for
      this line. A person checks it.</p></div>;
  }
  const gap = Math.abs(ours - theirs);
  const centre = (ours + theirs) / 2;
  const half = Math.max(gap * 2.5, Math.max(ours, theirs) * 0.01, 0.05);
  const lo = centre - half;
  const pos = (v: number) => Math.min(100, Math.max(0, ((v - lo) / (2 * half)) * 100));
  const anchor = (p: number) => (p > 75 ? "end" : p < 25 ? "start" : "middle");
  const pt = pos(theirs), po = pos(ours);
  const below = ours > theirs;                       // the customer pays less than our price
  return (
    <div className="ladder-line">
      {head}
      <div className="ladder" role="img"
           aria-label={`Customer price ${usd(theirs)} per ${line.uom}, our price ${usd(ours)}, difference ${usd(gap)}`}>
        <span className={`ladder-label above ${anchor(pt)}`} style={{ left: `${pt}%` }}>
          Their price <strong>{usd(theirs)}</strong></span>
        <div className="bar">
          <div className={`gap${below ? "" : " under"}`}
               style={{ left: `${Math.min(pt, po)}%`, width: `${Math.abs(po - pt)}%` }} />
          <span className="tick" style={{ left: `${pt}%` }} />
          <span className="tick ours" style={{ left: `${po}%` }} />
        </div>
        <span className={`ladder-label below ${anchor(po)}`} style={{ left: `${po}%` }}>
          Our price <strong>{usd(ours)}</strong></span>
      </div>
      <p className="small">
        {below ? `${usd(gap)} per ${line.uom} below our price` : `${usd(gap)} per ${line.uom} above our price`}
        {sap !== null && Math.abs(sap - ours) > 0.005 ? <span className="muted">. SAP has {usd(sap)}.</span> : null}
      </p>
    </div>
  );
}
