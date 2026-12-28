"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { STEPS, type Layer, type NodeId } from "@/lib/explainer";
import { CodeTabs } from "./CodeTabs";
import { LayerDiagram } from "./LayerDiagram";
import { StepActivity } from "./StepActivity";

const LAST = STEPS.length - 1;

/** The scroll story: steps on one side, the layer diagram pinned on the other. */
export function ClaimStory() {
  const sections = useRef<(HTMLElement | null)[]>([]);
  const [step, setStep] = useState(0);
  const [layers, setLayers] = useState<Layer[]>(() => STEPS.map((s) => s.layer));
  const [traced, setTraced] = useState<NodeId | null>(null);

  useEffect(() => {
    const pick = () => {
      const line = window.innerHeight * 0.62;
      const atEnd = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 4;
      const reached = sections.current.filter((s) => s && s.getBoundingClientRect().top < line).length;
      setStep(atEnd ? LAST : Math.max(0, reached - 1));
    };
    pick();
    window.addEventListener("scroll", pick, { passive: true });
    window.addEventListener("resize", pick);
    return () => {
      window.removeEventListener("scroll", pick);
      window.removeEventListener("resize", pick);
    };
  }, []);

  // A traced claim belongs to the memo step only.
  useEffect(() => setTraced(null), [step]);

  const goTo = useCallback((i: number) => {
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    sections.current[Math.min(LAST, Math.max(0, i))]?.scrollIntoView({ behavior: still ? "auto" : "smooth" });
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).closest("input, pre") || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "ArrowRight") goTo(step + 1);
      if (e.key === "ArrowLeft") goTo(step - 1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [step, goTo]);

  const showLayer = (i: number, layer: Layer) => {
    if (STEPS[i].snippets[layer]) setLayers((prev) => prev.map((l, j) => (j === i ? layer : l)));
  };

  return (
    <div className="hx-story">
      <div className="hx-stage">
        <LayerDiagram step={step} layer={layers[step]} traced={traced} onLayer={(l) => showLayer(step, l)} />
        <nav className="hx-nav" aria-label="Steps">
          <button onClick={() => goTo(step - 1)} disabled={step === 0}>Previous</button>
          <span aria-live="polite">{step + 1} of {STEPS.length}: {STEPS[step].action}</span>
          <button onClick={() => goTo(step + 1)} disabled={step === LAST}>Next</button>
        </nav>
      </div>
      <div className="hx-steps">
        {STEPS.map((s, i) => (
          <section key={s.id} className="hx-step" ref={(el) => { sections.current[i] = el; }}>
            {i === 0 && <h1>Follow one claim through shared memory</h1>}
            <h2>{s.title}</h2>
            <p>{s.body}</p>
            {s.activity && <StepActivity activity={s.activity} traced={traced} onTrace={setTraced} />}
            <CodeTabs step={s} layer={layers[i]} onLayer={(l) => showLayer(i, l)} />
          </section>
        ))}
      </div>
    </div>
  );
}
