import type { Metadata } from "next";
import Link from "next/link";
import { ClaimStory } from "@/components/explainer/ClaimStory";
import "./how-it-works.css";

export const metadata: Metadata = {
  title: "How it works — The Due-Diligence Room",
  description: "Follow one claim from two documents, through the agents and the memory core, into ArangoDB and back out into the memo.",
};

export default function HowItWorks() {
  return (
    <main className="hx">
      <header className="hx-header">
        <span><b>The Due-Diligence Room</b> How it works</span>
        <Link href="/" className="hx-back">Go to the room</Link>
      </header>
      <ClaimStory />
      <footer className="hx-footer">
        Documents, trust scores and the memo come from the demo’s replay. Claim wording and search results
        were recorded from a real run on 28 December 2026. Code is shortened from the repository.
      </footer>
    </main>
  );
}
