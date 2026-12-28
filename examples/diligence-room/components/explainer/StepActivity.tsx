"use client";

import { useState } from "react";
import {
  ARMS, ARR_DISPUTE, ARR_EVIDENCE_NODES, ARR_FINDING, SEARCH_QUESTION,
  beliefFrom, searchResults, type Activity, type Arm, type NodeId,
} from "@/lib/explainer";
import { RELIABILITY } from "@/lib/fixtures/reliability";

function Documents() {
  return (
    <div className="hx-docs">
      <div>
        <small>Pitch deck, 15 Jan 2026</small>
        We closed FY2025 at <mark className="hx-mark-deck">$8.0M ARR</mark>, up 3x year over year.
      </div>
      <div>
        <small>Audited filing, 10 Mar 2026</small>
        Total recognized revenue was <mark className="hx-mark-audit">$5.2M</mark> on an annualized (ARR) basis.
      </div>
    </div>
  );
}

function Belief() {
  const [deck, setDeck] = useState(true);
  const [audit, setAudit] = useState(true);
  const pct = Math.round(
    beliefFrom([...(deck ? [RELIABILITY.pitch_deck] : []), ...(audit ? [RELIABILITY.audited_filing] : [])]) * 100,
  );
  return (
    <div className="hx-play">
      <p>How well supported is “ARR” in the graph? Pick its sources.</p>
      <label><input type="checkbox" checked={deck} onChange={(e) => setDeck(e.target.checked)} />Deck (trust {RELIABILITY.pitch_deck})</label>
      <label><input type="checkbox" checked={audit} onChange={(e) => setAudit(e.target.checked)} />Audit (trust {RELIABILITY.audited_filing})</label>
      <div className="hx-big" aria-live="polite">{pct}% belief</div>
      <div className="hx-meter"><div style={{ width: `${pct}%` }} /></div>
      <span className="hx-note">belief = 1 − 0.5<sup>sum of trust</sup></span>
    </div>
  );
}

function searchNote(on: ReadonlySet<Arm>): string {
  if (!on.has("keyword") && !on.has("meaning")) {
    return on.has("graph")
      ? "Graph search starts from what the other two find, so on its own it returns nothing."
      : "Switch a search on.";
  }
  if (on.size === 3) return "With all three on, keyword and meaning already agree. Switch one off to see graph search fill in.";
  if (on.has("graph")) return "Claims with a graph position were lifted by their links to the top results.";
  return "Switch graph on to see which claims its links bring in.";
}

function Search() {
  const [on, setOn] = useState<ReadonlySet<Arm>>(new Set(ARMS.map((a) => a.id)));
  const toggle = (arm: Arm) =>
    setOn((prev) => {
      const next = new Set(prev);
      if (!next.delete(arm)) next.add(arm);
      return next;
    });
  return (
    <div className="hx-play">
      <p className="hx-question">“{SEARCH_QUESTION}”</p>
      {ARMS.map((a) => (
        <label key={a.id}><input type="checkbox" checked={on.has(a.id)} onChange={() => toggle(a.id)} />{a.label}</label>
      ))}
      <ol className="hx-results">
        {searchResults(on).map((row) => (
          <li key={`${row.agent}:${row.text}`} className={row.ranks.graph ? "hx-via-graph" : undefined}>
            {row.text.split(". Source:")[0]}
            <span>
              {row.agent} agent · {ARMS.filter((a) => row.ranks[a.id]).map((a) => `${a.id} #${row.ranks[a.id]}`).join(", ")}
            </span>
          </li>
        ))}
      </ol>
      <span className="hx-note" aria-live="polite">{searchNote(on)}</span>
    </div>
  );
}

function Finding() {
  return (
    <div className="hx-play">
      <span className="hx-big">$8.0M → $5.2M</span>
      <p>{ARR_DISPUTE.summary}</p>
    </div>
  );
}

function Evidence({ traced, onTrace }: { traced: NodeId | null; onTrace: (id: NodeId | null) => void }) {
  return (
    <div className="hx-evidence">
      <h3>{ARR_FINDING.title}</h3>
      {ARR_FINDING.evidence.map((line, i) => {
        const id = ARR_EVIDENCE_NODES[i];
        return (
          <button key={line} aria-pressed={traced === id} onClick={() => onTrace(traced === id ? null : id)}>
            {line}
          </button>
        );
      })}
      <span className="hx-note">Select a source to find it in the graph.</span>
    </div>
  );
}

interface Props {
  activity: Activity;
  traced: NodeId | null;
  onTrace: (id: NodeId | null) => void;
}

/** The hands-on part of a step. */
export function StepActivity({ activity, traced, onTrace }: Props) {
  switch (activity) {
    case "documents": return <Documents />;
    case "belief": return <Belief />;
    case "search": return <Search />;
    case "finding": return <Finding />;
    case "evidence": return <Evidence traced={traced} onTrace={onTrace} />;
  }
}
