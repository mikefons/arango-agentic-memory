import { jsonSchema, isStepCount, streamText, tool, wrapLanguageModel } from 'ai';
import { MockLanguageModelV4, simulateReadableStream } from 'ai/test';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { arangoMemory, flush, prime } from '../src/index.js';

const OPTS = { coreUrl: 'http://core', tenantId: 't1', agentId: 'a1' };
const ANSWER = { content: [{ type: 'text', text: 'answer' }] };

interface Init { body?: string; signal?: AbortSignal | null }
type Reply = { ok: boolean; status?: number; json: () => Promise<unknown> };

const ok = (data: unknown = {}): Reply => ({ ok: true, status: 200, json: async () => data });
const failed = (status: number): Reply => ({ ok: false, status, json: async () => ({}) });
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** A core that takes `delay` ms per call and logs when each call starts and finishes. */
function slowCore(delay: number) {
  const log: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: Init) => {
    const body = JSON.parse(init?.body ?? '{}');
    const name = body.content ?? body.tool_name ?? url.split('/').pop();
    log.push(`start ${name}`);
    await sleep(delay);
    log.push(`done ${name}`);
    return ok({ step_id: 'S1' });
  }));
  return log;
}

/** A core that never answers; like real fetch, it rejects only when its signal aborts. */
function hungCore() {
  vi.stubGlobal('fetch', vi.fn((_url: string, init?: Init) =>
    new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(init.signal!.reason));
    })));
}

function userPrompt(text: string) {
  return [{ role: 'user', content: [{ type: 'text', text }] }];
}

function toolPrompt() {
  return [
    ...userPrompt('ask'),
    { role: 'assistant', content: [{ type: 'tool-call', toolCallId: 'tc1', toolName: 'search', input: {} }] },
    { role: 'tool', content: [{ type: 'tool-result', toolCallId: 'tc1', toolName: 'search', output: { type: 'json', value: {} } }] },
  ];
}

const generate = (mw: ReturnType<typeof arangoMemory>, prompt: unknown = userPrompt('ask')) =>
  mw.wrapGenerate!({ doGenerate: async () => ANSWER as any, params: { prompt } as any, model: {} as any });

function textStream() {
  return new ReadableStream({
    start(c) {
      c.enqueue({ type: 'text-delta', id: '1', delta: 'answer' });
      c.close();
    },
  });
}

async function streamed(mw: ReturnType<typeof arangoMemory>, prompt: unknown = userPrompt('ask')) {
  const out: any = await mw.wrapStream!({
    doStream: async () => ({ stream: textStream() }) as any,
    params: { prompt } as any,
    model: {} as any,
  });
  const reader = out.stream.getReader();
  while (!(await reader.read()).done) { /* consume */ }
}

afterEach(() => vi.unstubAllGlobals());

describe('syncWrites waits for the writes', () => {
  it('generate returns after the user turn, then the reply, are committed', async () => {
    const log = slowCore(20);
    await generate(arangoMemory({ ...OPTS, syncWrites: true }));
    expect(log).toEqual([
      'start ask', 'done ask', 'start [assistant] answer', 'done [assistant] answer',
    ]);
  });

  it('generate returns after tool steps are committed', async () => {
    const log = slowCore(20);
    await generate(arangoMemory({ ...OPTS, syncWrites: true }), toolPrompt());
    expect(log).toContain('done search');
  });

  it('stream ends after both turns are committed, in order', async () => {
    const log = slowCore(20);
    await streamed(arangoMemory({ ...OPTS, syncWrites: true }));
    expect(log).toEqual([
      'start ask', 'done ask', 'start [assistant] answer', 'done [assistant] answer',
    ]);
  });

  it('stream waits for the user turn and steps when responses are not captured', async () => {
    const log = slowCore(20);
    await streamed(
      arangoMemory({ ...OPTS, syncWrites: true, captureResponses: false }), toolPrompt(),
    );
    expect(log).toContain('done ask');
    expect(log).toContain('done search');
  });

  it('streamText finishes only after the writes', async () => {
    const log = slowCore(40);
    const model = wrapLanguageModel({
      model: new MockLanguageModelV4({
        doStream: async () => ({
          stream: simulateReadableStream({
            chunks: [
              { type: 'text-start', id: '1' },
              { type: 'text-delta', id: '1', delta: 'answer' },
              { type: 'text-end', id: '1' },
              {
                type: 'finish',
                finishReason: { unified: 'stop', raw: 'stop' },
                usage: { inputTokens: { total: 1 }, outputTokens: { total: 1 } },
              },
            ] as any,
          }),
        }),
      }),
      middleware: arangoMemory({ ...OPTS, syncWrites: true }),
    });
    const result = streamText({
      model, prompt: 'ask', stopWhen: isStepCount(2),
      tools: { noop: tool({ inputSchema: jsonSchema({ type: 'object' }), execute: async () => 1 }) },
      onFinish: () => { log.push('onFinish'); },
    });
    await result.consumeStream();
    await vi.waitFor(() => expect(log).toContain('onFinish'));
    expect(log.indexOf('done [assistant] answer')).toBeGreaterThan(-1);
    expect(log.indexOf('done [assistant] answer')).toBeLessThan(log.indexOf('onFinish'));
  });
});

describe('background writes (syncWrites off)', () => {
  it('generate does not wait, and hands each write to waitUntil', async () => {
    const log = slowCore(20);
    const pending: Promise<unknown>[] = [];
    await generate(arangoMemory({ ...OPTS, waitUntil: (p) => pending.push(p) }), toolPrompt());
    expect(log.filter((l) => l.startsWith('done'))).toEqual([]);
    await Promise.all(pending);
    expect(log).toEqual(expect.arrayContaining(['done ask', 'done [assistant] answer', 'done search']));
    expect(log.indexOf('done ask')).toBeLessThan(log.indexOf('start [assistant] answer'));
  });

  it('stream does not wait, and hands each write to waitUntil', async () => {
    const log = slowCore(20);
    const pending: Promise<unknown>[] = [];
    await streamed(arangoMemory({ ...OPTS, waitUntil: (p) => pending.push(p) }));
    expect(log).not.toContain('done [assistant] answer');
    await Promise.all(pending);
    expect(log).toContain('done [assistant] answer');
  });

  it('a throwing waitUntil does not break the turn', async () => {
    slowCore(1);
    const mw = arangoMemory({ ...OPTS, waitUntil: () => { throw new Error('no request context'); } });
    await expect(generate(mw)).resolves.toBe(ANSWER);
  });
});

describe('failures are reported', () => {
  it('onError gets a rejected store with its status', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => failed(503)));
    const onError = vi.fn();
    await generate(arangoMemory({ ...OPTS, syncWrites: true, onError }));
    expect(onError).toHaveBeenCalledTimes(2);
    expect(onError.mock.calls[0][0]).toMatchObject({ operation: 'store', reason: 'http', status: 503 });
  });

  it('onError gets a rejected tool step', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) =>
      url.endsWith('/v1/step') ? failed(403) : ok()));
    const onError = vi.fn();
    await generate(arangoMemory({ ...OPTS, syncWrites: true, onError }), toolPrompt());
    expect(onError).toHaveBeenCalledWith(
      expect.objectContaining({ operation: 'step', reason: 'http', status: 403 }),
    );
  });

  it('onError gets a network fault from a background write', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed'); }));
    const onError = vi.fn();
    await generate(arangoMemory({ ...OPTS, onError, captureResponses: false }));
    await vi.waitFor(() => expect(onError).toHaveBeenCalledWith(
      expect.objectContaining({ operation: 'store', reason: 'error' }),
    ));
  });

  it('writes give up after writeTimeoutMs', async () => {
    hungCore();
    const onError = vi.fn();
    await generate(
      arangoMemory({ ...OPTS, syncWrites: true, writeTimeoutMs: 20, onError }), toolPrompt(),
    );
    expect(onError.mock.calls.map((c) => `${c[0].operation} ${c[0].reason}`).sort())
      .toEqual(['step timeout', 'store timeout', 'store timeout']);
  });

  it('a failed step stops the batch, and the rest go with a later call', async () => {
    let down = true;
    const tools: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: Init) => {
      if (!url.endsWith('/v1/step')) return ok();
      tools.push(JSON.parse(init!.body!).tool_name);
      return down ? failed(503) : ok({ step_id: 'S' });
    }));
    const two = [
      ...toolPrompt(),
      { role: 'assistant', content: [{ type: 'tool-call', toolCallId: 'tc2', toolName: 'book', input: {} }] },
      { role: 'tool', content: [{ type: 'tool-result', toolCallId: 'tc2', toolName: 'book', output: { type: 'json', value: {} } }] },
    ];
    const mw = arangoMemory({ ...OPTS, syncWrites: true });
    await generate(mw, two);
    expect(tools).toEqual(['search']);
    down = false;
    await generate(mw, two);
    expect(tools).toEqual(['search', 'book']);
  });

  it('a throwing or rejecting callback does not break the turn', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => failed(500)));
    const throwing = arangoMemory({ ...OPTS, syncWrites: true, onError: () => { throw new Error('x'); } });
    await expect(generate(throwing)).resolves.toBe(ANSWER);
    const rejecting = arangoMemory({ ...OPTS, syncWrites: true, onError: async () => { throw new Error('x'); } });
    await expect(generate(rejecting)).resolves.toBe(ANSWER);
  });

  it('onDegraded gets a failed retrieval and the turn goes on without memory', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => failed(401)));
    const onDegraded = vi.fn();
    const params: any = { prompt: userPrompt('ask') };
    const out = await arangoMemory({ ...OPTS, onDegraded })
      .transformParams!({ params, type: 'generate', model: {} as any });
    expect(out).toBe(params);
    expect(onDegraded).toHaveBeenCalledWith(
      expect.objectContaining({ operation: 'retrieve', reason: 'http', status: 401 }),
    );
  });

  it('onDegraded gets a retrieval timeout', async () => {
    hungCore();
    const onDegraded = vi.fn();
    await arangoMemory({ ...OPTS, retrieveTimeoutMs: 20, onDegraded })
      .transformParams!({ params: { prompt: userPrompt('ask') } as any, type: 'generate', model: {} as any });
    expect(onDegraded).toHaveBeenCalledWith(
      expect.objectContaining({ operation: 'retrieve', reason: 'timeout' }),
    );
  });
});

describe('timeouts', () => {
  it('retrieval waits 2.5 s by default', async () => {
    const spy = vi.spyOn(AbortSignal, 'timeout');
    vi.stubGlobal('fetch', vi.fn(async () => ok({ context: '' })));
    await arangoMemory(OPTS)
      .transformParams!({ params: { prompt: userPrompt('ask') } as any, type: 'generate', model: {} as any });
    expect(spy).toHaveBeenCalledWith(2500);
    spy.mockRestore();
  });

  it('prime returns an empty briefing when the core hangs', async () => {
    hungCore();
    const res = await prime({ coreUrl: 'http://core', task: 't', tenantId: 't', agentId: 'a', timeoutMs: 20 });
    expect(res.hits).toEqual([]);
  });

  it('flush allows the server its barrier time plus a margin', async () => {
    const spy = vi.spyOn(AbortSignal, 'timeout');
    vi.stubGlobal('fetch', vi.fn(async () => ok({ status: 'flushed' })));
    await flush({ coreUrl: 'http://core', tenantId: 't', agentId: 'a', timeoutMs: 30_000 });
    expect(spy).toHaveBeenLastCalledWith(40_000);
    await flush({ coreUrl: 'http://core', tenantId: 't', agentId: 'a' });
    expect(spy).toHaveBeenLastCalledWith(15_000);
    spy.mockRestore();
  });
});
