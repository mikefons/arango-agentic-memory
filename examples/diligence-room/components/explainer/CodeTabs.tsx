import { LAYERS, tokenize, type ExplainerStep, type Layer } from "@/lib/explainer";

interface Props {
  step: ExplainerStep;
  layer: Layer;
  onLayer: (layer: Layer) => void;
}

/** One moment seen from each layer: the agent's call, the HTTP request, the AQL. */
export function CodeTabs({ step, layer, onLayer }: Props) {
  const snippet = step.snippets[layer];
  return (
    <div>
      <div className="hx-tabs" role="group" aria-label="Show code for">
        {LAYERS.map((l) => (
          <button
            key={l.id}
            aria-pressed={l.id === layer}
            disabled={!step.snippets[l.id]}
            title={step.snippets[l.id] ? undefined : "This layer isn’t the focus of this step"}
            onClick={() => onLayer(l.id)}
          >
            {l.label}
          </button>
        ))}
      </div>
      {snippet && (
        <div className="hx-code">
          <pre tabIndex={0}>
            {tokenize(snippet.code).map((t, i) =>
              t.kind === "plain" ? t.text : <span key={i} className={`hx-tok-${t.kind}`}>{t.text}</span>,
            )}
          </pre>
          <div className="hx-src">Shortened from {snippet.source}</div>
        </div>
      )}
    </div>
  );
}
