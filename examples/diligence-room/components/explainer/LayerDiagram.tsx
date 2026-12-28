import { STEPS, type FlowTone, type Layer, type NodeId } from "@/lib/explainer";

const AGENTS: [NodeId, string][] = [
  ["financial", "Financial"], ["legal", "Legal"], ["technical", "Technical"],
  ["market", "Market"], ["redteam", "Red-team"], ["synthesis", "Synthesis"],
];
const CORE: [NodeId, string][] = [["queue", "Write queue"], ["embed", "Embed"], ["extract", "Extract"], ["read", "Read"]];
const BANDS: [Layer, string, number, number][] = [
  ["agents", "Agents", 1, 98], ["core", "Memory core", 108, 72], ["database", "ArangoDB", 190, 219],
];
const CLAIMS: { id: NodeId; x: number; y: number; label: string; tone: string }[] = [
  { id: "deck-claim", x: 60, y: 254, label: "$8.0M claim", tone: "deck" },
  { id: "audit-claim", x: 60, y: 362, label: "$5.2M claim", tone: "audit" },
  { id: "dispute", x: 352, y: 242, label: "ARR dispute", tone: "finding" },
];
const ENTITIES: { id: NodeId; x: number; y: number; r: number; label: string; labelY: number }[] = [
  { id: "deck-value", x: 194, y: 246, r: 10, label: "$8.0M", labelY: 231 },
  { id: "audit-value", x: 194, y: 370, r: 14, label: "$5.2M", labelY: 399 },
  { id: "arr", x: 236, y: 306, r: 17, label: "ARR", labelY: 337 },
  { id: "northwind", x: 352, y: 312, r: 24, label: "Northwind Robotics", labelY: 352 },
];
const MENTIONS = ["M106 255L182 246", "M106 258L220 301", "M106 362L178 370", "M106 358L220 312"];
const RELATIONS = ["M227 291L200 255", "M229 322L201 358", "M328 311L253 307", "M330 302L204 250"];
const TONES: FlowTone[] = ["write", "store", "finding"];

const firstActive = (id: NodeId) => STEPS.findIndex((s) => s.active.includes(id));

interface Props {
  step: number;
  layer: Layer;
  /** A claim picked in the memo: everything else in the database dims. */
  traced: NodeId | null;
  onLayer: (layer: Layer) => void;
}

/** The three layers with the current step's reads and writes moving between them. */
export function LayerDiagram({ step, layer, traced, onLayer }: Props) {
  const current = STEPS[step];
  const node = (id: NodeId) => {
    if (step < firstActive(id)) return "hx-node hx-hidden";
    if (traced) return traced === id ? "hx-node" : "hx-node hx-faded";
    return current.active.includes(id) ? "hx-node" : "hx-node hx-resting";
  };
  const edges = step < firstActive("arr") ? "hx-hidden" : traced ? "hx-faded" : "";
  const box = (id: NodeId, label: string, x: number, y: number, width: number) => (
    <g key={id} className={current.active.includes(id) ? "hx-box hx-on" : "hx-box"}>
      <rect x={x - width / 2} y={y - 17} width={width} height={34} rx={6} />
      <text x={x} y={y + 4} textAnchor="middle">{label}</text>
    </g>
  );

  return (
    <svg className="hx-diagram" viewBox="0 0 440 410" role="img" aria-label={`Agents, memory core and ArangoDB. ${current.action}.`}>
      <defs>
        {TONES.map((t) => (
          <marker key={t} id={`hx-arrow-${t}`} className={`hx-${t}`} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M0 0L8 4L0 8z" fill="currentColor" />
          </marker>
        ))}
      </defs>
      {BANDS.map(([id, , y, height]) => (
        <rect
          key={id}
          className={`hx-band${layer === id ? " hx-band-on" : ""}${current.snippets[id] ? " hx-band-code" : ""}`}
          x={1} y={y} width={438} height={height} rx={8}
          onClick={() => onLayer(id)}
        />
      ))}
      <g pointerEvents="none">
        {BANDS.map(([id, label, y]) => <text key={id} className="hx-cap" x={12} y={y + 19}>{label}</text>)}
        <g className={step === 0 ? "hx-doc" : "hx-doc hx-faded"}>
          <rect x={184} y={8} width={44} height={22} />
          <rect x={234} y={8} width={44} height={22} />
          <text x={206} y={23} textAnchor="middle">Deck</text>
          <text x={256} y={23} textAnchor="middle">Audit</text>
        </g>
        {AGENTS.map(([id, label], i) => box(id, label, 40 + i * 72, 72, 69))}
        {CORE.map(([id, label], i) => box(id, label, 62 + i * 105, 152, 94))}
        <g className={`hx-node hx-edges ${edges}`}>
          {MENTIONS.map((d) => <path key={d} d={d} strokeDasharray="3 4" />)}
          {RELATIONS.map((d) => <path key={d} d={d} />)}
        </g>
        {ENTITIES.map((e) => (
          <g key={e.id} className={`${node(e.id)} hx-entity`}>
            <circle cx={e.x} cy={e.y} r={e.r} />
            <text x={e.x} y={e.labelY} textAnchor="middle">{e.label}</text>
          </g>
        ))}
        {CLAIMS.map((c) => (
          <g key={c.id} className={`${node(c.id)} hx-claim hx-claim-${c.tone}`}>
            <rect x={c.x - 46} y={c.y - 15} width={92} height={30} rx={3} />
            <text x={c.x} y={c.y + 4} textAnchor="middle">{c.label}</text>
          </g>
        ))}
        {current.flows.map((f, i) => (
          <g key={`${current.id}-${i}`} className={`hx-flow hx-${f.tone}`}>
            <path d={f.path} markerEnd={`url(#hx-arrow-${f.tone})`} />
            <circle r={4.5}>
              <animateMotion dur="1.8s" begin={`-${i * 0.25}s`} repeatCount="indefinite" path={f.path} />
            </circle>
          </g>
        ))}
      </g>
    </svg>
  );
}
