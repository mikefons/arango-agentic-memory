import { readFileSync } from 'node:fs';
import { describe, expect, it, vi } from 'vitest';
import { ArangoMemoryError, MemoryClient } from '../src/index.js';

const ctx = { tenant_id: 't', agent_id: 'a' };

function client(reply: () => Response | Promise<Response> = () => Response.json({})) {
  const fetch = vi.fn(async (_url: string | URL | Request, _init?: RequestInit) => reply());
  const memory = new MemoryClient({ baseUrl: 'http://core//', apiKey: 'k', fetch });
  const sent = () => {
    const [url, init] = fetch.mock.calls[0]!;
    return {
      url: String(url),
      method: init?.method,
      headers: init?.headers as Record<string, string>,
      body: init?.body ? JSON.parse(init.body as string) : undefined,
    };
  };
  return { memory, fetch, sent };
}

describe('MemoryClient requests', () => {
  it('sends the bearer key and JSON body, without doubled slashes', async () => {
    const { memory, sent } = client();
    await memory.retrieve({ query: 'q', ctx });
    expect(sent()).toEqual({
      url: 'http://core/v1/retrieve',
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: 'Bearer k' },
      body: { query: 'q', ctx },
    });
  });

  it('fills in write access on a write, and keeps an explicit level', async () => {
    const first = client();
    await first.memory.store({ content: 'c', ctx });
    expect(first.sent().body.ctx.access_level).toBe('write');

    const second = client();
    await second.memory.store({ content: 'c', ctx: { ...ctx, access_level: 'read' } });
    expect(second.sent().body.ctx.access_level).toBe('read');

    const bulk = client();
    await bulk.memory.storeMany({ items: [{ content: 'a' }, { content: 'b', pin: true }], ctx });
    expect(bulk.sent()).toEqual({
      url: 'http://core/v1/store_many',
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: 'Bearer k' },
      body: {
        items: [{ content: 'a' }, { content: 'b', pin: true }],
        ctx: { ...ctx, access_level: 'write' },
      },
    });
  });

  it('never fills in write access for forget', async () => {
    const { memory, sent } = client();
    await memory.forget({ tenant_id: 't' });
    expect(sent().body).toEqual({ tenant_id: 't' });
  });

  it('encodes query parameters and drops missing ones', async () => {
    const { memory, sent } = client();
    await memory.entities({ tenant_id: 'room:a b', label: undefined, limit: 5 });
    expect(sent().url).toBe('http://core/v1/entities?tenant_id=room%3Aa+b&limit=5');

    const mem = client();
    await mem.memory.memories({
      tenant_id: 'room:nw',
      agent_ids: ['financial', 'legal'],
      limit: 200,
      include_observations: false,
    });
    expect(mem.sent().url).toBe(
      'http://core/v1/memories?tenant_id=room%3Anw&agent_ids=financial&agent_ids=legal&limit=200&include_observations=false',
    );
  });

  it('covers every route in the schema', () => {
    const schema = JSON.parse(readFileSync(new URL('../openapi.json', import.meta.url), 'utf8'));
    const source = readFileSync(new URL('../src/index.ts', import.meta.url), 'utf8');
    const missing = Object.keys(schema.paths).filter((path) => !source.includes(`'${path}'`));
    expect(missing).toEqual([]);
  });
});

describe('MemoryClient failures', () => {
  it('reports an error status with the core detail', async () => {
    const { memory } = client(() => Response.json({ detail: 'tenant mismatch' }, { status: 403 }));
    await expect(memory.graph('t')).rejects.toMatchObject({
      reason: 'http', status: 403, detail: 'tenant mismatch', path: '/v1/graph',
    });
  });

  it('reports an error status whose body is not JSON', async () => {
    const { memory } = client(() => new Response('bad gateway', { status: 502 }));
    await expect(memory.health()).rejects.toMatchObject({ reason: 'http', status: 502 });
  });

  it('reports a network failure', async () => {
    const { memory } = client(() => Promise.reject(new TypeError('refused')));
    await expect(memory.health()).rejects.toBeInstanceOf(ArangoMemoryError);
    await expect(memory.health()).rejects.toMatchObject({ reason: 'network' });
  });

  it('tells a deadline from a caller abort', async () => {
    const hang = (_url: unknown, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        const fail = () => reject(init!.signal!.reason);
        if (init!.signal!.aborted) fail();
        else init!.signal!.addEventListener('abort', fail);
      });
    const memory = new MemoryClient({ baseUrl: 'http://core', fetch: hang });
    await expect(memory.health({ timeoutMs: 5 })).rejects.toMatchObject({ reason: 'timeout' });
    await expect(memory.health({ signal: AbortSignal.abort() })).rejects.toMatchObject({
      reason: 'aborted',
    });
  });

  it('resolves ready() for a 503', async () => {
    const body = { status: 'unavailable', arango: false };
    const { memory } = client(() => Response.json(body, { status: 503 }));
    await expect(memory.ready()).resolves.toEqual(body);
  });
});
