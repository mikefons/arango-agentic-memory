import {
  convertToModelMessages,
  createUIMessageStreamResponse,
  isStepCount,
  streamText,
  toUIMessageStream,
  wrapLanguageModel,
  type UIMessage,
} from "ai";
import { arangoMemory, type MemoryFailure } from "@arango-memory/vercel";
import { DM_SYSTEM } from "@/lib/prompt";
import { getFlags } from "@/lib/flags";
import { resolveModel } from "@/lib/model";
import { makeTools, type GameState } from "@/lib/tools";
import { firstExpedition, GUILD_TIER } from "@/lib/expedition";
import { persona } from "@/lib/personas";
import { START_ROOM } from "@/lib/world";

const HINT_INSTRUCTION =
  "\n\nThe player may be stuck: weave one gentle, diegetic hint toward an " +
  "unresolved contradiction into your narration, without naming the lie outright.";

export const maxDuration = 30;

// Strip any trailing slash so `${coreUrl}/v1/...` never becomes `//v1/...` (→ 404).
const CORE_URL = (process.env.CORE_URL ?? "http://127.0.0.1:8080").replace(/\/+$/, "");
const CORE_API_KEY = process.env.CORE_API_KEY;  // bearer key when the core enforces auth (§17)

// One playthrough = one tenant. Within it, each expedition is an ephemeral hero
// (its own agent_id); the shared guild ledger (GUILD_TIER) outlives them (E-1).
const TENANT = "dungeon-player";

function logFailure({ operation, reason, status }: MemoryFailure): void {
  console.error(
    `memory ${operation} failed: reason=${reason}${status ? ` status=${status}` : ""}`,
  );
}

export async function POST(req: Request) {
  const { messages, gameState }: { messages: UIMessage[]; gameState?: GameState } = await req.json();
  const state: GameState = gameState ?? {
    roomId: START_ROOM,
    inventory: [],
    heardClaims: [],
    caughtClaims: [],
    ...firstExpedition(),
  };
  const session = `expedition-${state.expedition}`;
  // World-fact tools write to the shared guild ledger so their findings outlive the hero.
  const ctx = { tenant_id: TENANT, agent_id: GUILD_TIER, session_id: session };

  // The hero's DM: its own private conversational memory (agent_id = heroId), reading
  // across itself + the guild ledger in one fused pass (MA-2 read_agent_ids).
  const model = wrapLanguageModel({
    model: resolveModel(),
    middleware: arangoMemory({
      coreUrl: CORE_URL,
      tenantId: TENANT,
      agentId: state.heroId,
      sessionId: session,
      readAgentIds: [state.heroId, GUILD_TIER],
      mode: "full",
      apiKey: CORE_API_KEY,
      // The adapter reports failures only through these; without them a turn just has no memory.
      onError: logFailure,
      onDegraded: logFailure,
    }),
  });

  const WARY =
    "\n\nA guild hero recently perished to a false accusation. The keep's people are on edge: " +
    "NPCs are terser, warier, slower to trust — reflect this in their manner.";

  const flags = await getFlags();
  // This expedition's hero has a persona (E-3) — its voice colors the narration.
  const system =
    DM_SYSTEM +
    persona(state.expedition).voice +
    (state.wary ? WARY : "") +
    (flags.hint ? HINT_INSTRUCTION : "");
  const result = streamText({
    model,
    instructions: system,
    messages: await convertToModelMessages(messages),
    tools: makeTools(ctx, state),
    stopWhen: isStepCount(5),
  });

  return createUIMessageStreamResponse({
    stream: toUIMessageStream({ stream: result.stream }),
  });
}
