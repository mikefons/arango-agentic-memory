"""HTTP calls, the helpers they go through, and gateway rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from arango_memory_hub.facts import RouteCall
from arango_memory_hub.hub_file import parse_hub_file
from arango_memory_hub.read.paths import normal
from arango_memory_hub.read.repository import read_repository

from .repo_builder import make_repo

Call = tuple[str | None, str | None, tuple[str, ...]]


def calls(tmp_path: Path, files: dict[str, str]) -> list[RouteCall]:
    facts = read_repository(make_repo(tmp_path / "repo", files))
    return [c for f in facts.files for c in f.calls]


def short(found: list[RouteCall]) -> set[Call]:
    return {(c.method, c.path, tuple(c.base)) for c in found}


def test_python_clients(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "settings.py": (
            "import os\n"
            "BILLING_URL = os.environ.get('BILLING_URL', 'http://billing:8000/api')\n"
            "USERS = os.environ['USERS_URL']\n"
        ),
        "a.py": (
            "import httpx, requests\n"
            "from settings import BILLING_URL, USERS\n"
            "import settings\n"
            "requests.get(f'{BILLING_URL}/invoices/{number}?x=1')\n"
            "requests.post(USERS + '/users/' + name + '/keys', json={})\n"
            "httpx.request('PUT', '{}/users/{}'.format(settings.USERS, 3))\n"
            "httpx.delete('%s/users/%s' % (USERS, 3))\n"
            "with httpx.Client(base_url=BILLING_URL) as client:\n"
            "    client.patch('invoices/1')\n"
            "    client.request(method='post', url='/invoices')\n"
            "async def go():\n"
            "    async with aiohttp.ClientSession() as session:\n"
            "        async with session.get('http://user:pw@stock:9000/levels') as r: ...\n"
            "session = requests.Session()\n"
            "session.head('https://example.com')\n"
        ),
    })  # fmt: skip
    billing = ("env:BILLING_URL", "host:billing:8000")
    assert short(found) == {
        ("GET", "/api/invoices/{}", billing),
        ("POST", "/users/{}/keys", ("env:USERS_URL",)),
        ("PUT", "/users/{}", ("env:USERS_URL",)),
        ("DELETE", "/users/{}", ("env:USERS_URL",)),
        ("PATCH", "/api/invoices/1", billing),
        ("POST", "/api/invoices", billing),
        ("GET", "/levels", ("host:stock:9000",)),
        ("HEAD", "/", ("host:example.com",)),
    }


def test_typescript_clients(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}} // note',
        "src/lib/api.ts": (
            "import axios from 'axios';\n"
            "export const api = axios.create({ baseURL: import.meta.env.VITE_API_URL });\n"
            "export const ORDERS = process.env.ORDERS_URL ?? 'http://localhost:4000';\n"
        ),
        "src/a.ts": (
            "import { api, ORDERS } from '@/lib/api';\n"
            "import axios from 'axios';\n"
            "import createClient from 'openapi-fetch';\n"
            "api.get(`/users/${id}`);\n"
            "axios({ method: 'put', url: `${ORDERS}/orders/${id}` });\n"
            "axios.post<Order>(`${ORDERS}/orders`, body);\n"
            "await fetch('/api/me');\n"
            "await fetch(new URL('/orders', ORDERS), { method: 'DELETE', headers });\n"
            "await fetch(`/search${query}`, { method });\n"
            "const typed = createClient<paths>({ baseUrl: ORDERS });\n"
            "typed.GET('/orders/{id}', { params: { path: { id: '1' } } });\n"
            "class S { constructor(private http: HttpClient) {} x() { this.http.get('/s'); } }\n"
        ),
    })  # fmt: skip
    orders = ("env:ORDERS_URL", "host:localhost:4000")
    assert short(found) == {
        ("GET", "/users/{}", ("env:VITE_API_URL",)),
        ("PUT", "/orders/{}", orders),
        ("POST", "/orders", orders),
        ("GET", "/api/me", ()),
        ("DELETE", "/orders", orders),
        (None, "/search", ()),
        ("GET", "/orders/{}", orders),
        ("GET", "/s", ("name:http",)),
    }


def test_helpers_are_followed_to_the_call(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "src/client.ts": (
            "export class Client {\n"
            "  #base; #fetch;\n"
            "  constructor(o: Options) {\n"
            "    this.#base = o.baseUrl;\n"
            "    this.#fetch = o.fetch ?? ((url, init) => fetch(url, init));\n"
            "  }\n"
            "  list() { return this.#get('/items'); }\n"
            "  add(body) { return this.#write(`/items/${body.id}`, body); }\n"
            "  #get(path) { return this.#send(path, { method: 'GET' }); }\n"
            "  #write(path, body) { return this.#post(path, body); }\n"
            "  #post(path, body) { return this.#send(path, { method: 'POST', body }); }\n"
            "  async #send(path, init) {\n"
            "    return this.#fetch(`${this.#base}${path}`, { ...init, cache: 'no-store' });\n"
            "  }\n"
            "}\n"
        ),
        "src/http.ts": (
            "export const request = ({ path, method = 'GET' }) =>\n"
            "  fetch(process.env.API_URL + path, { method });\n"
            "export async function postJson(url: string, body: unknown) {\n"
            "  return fetch(url, { method: 'POST', body: JSON.stringify(body) });\n"
            "}\n"
            "const write = (kind: 'a' | 'b') => postJson(`/v1/${kind}`, {});\n"
            "write('a'); write('b');\n"
        ),
        "src/use.ts": (
            "import { request, postJson } from './http';\n"
            "request({ path: '/one' });\n"
            "request({ path: '/two', method: 'DELETE' });\n"
            "postJson('/three', {});\n"
        ),
    })  # fmt: skip
    assert short(found) == {
        ("GET", "/items", ("name:baseUrl",)),
        ("POST", "/items/{}", ("name:baseUrl",)),
        ("GET", "/one", ("env:API_URL",)),
        ("DELETE", "/two", ("env:API_URL",)),
        ("POST", "/three", ()),
        ("POST", "/v1/a", ()),
        ("POST", "/v1/b", ()),
    }
    assert {c.via for c in found} >= {"helper:get", "helper:write", "helper:postJson"}


def test_a_generated_client_is_read(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "src/client/sdk.gen.ts": (
            "export class Items {\n"
            "  static read(data) {\n"
            "    return __request(OpenAPI, { method: 'GET', url: '/api/v1/items/{id}' });\n"
            "  }\n"
            "}\n"
            "export const add = (o) => (o.client ?? client).post<R>({ url: '/items', ...o });\n"
        ),
    })  # fmt: skip
    assert {(c.method, c.path) for c in found} == {("GET", "/api/v1/items/{}"), ("POST", "/items")}


def test_a_generated_python_client_is_read(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "raw.py": (
            "class Users:\n"
            "    def __init__(self, *, client_wrapper): self._client_wrapper = client_wrapper\n"
            "    def update(self, id):\n"
            "        self._client_wrapper.httpx_client.request(\n"
            "            f'api/users/{quote(id)}/', method='PATCH', json={})\n"
            "    def list(self):\n"
            "        self._client_wrapper.httpx_client.request('api/users/', method='GET')\n"
            "    def other(self):\n"
            "        self._client_wrapper.httpx_client.request('hello', method='GET')\n"
        ),
    })  # fmt: skip
    base = ("name:httpx_client",)
    assert short(found) == {("PATCH", "/api/users/{}", base), ("GET", "/api/users", base)}


def test_an_openapi_client_under_any_name(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "src/a.ts": "shop.GET('/v1/orders/{id}', {}); shop.GET('orders'); shop.get('/v1/x');\n",
    })  # fmt: skip
    assert [(c.method, c.path) for c in found] == [("GET", "/v1/orders/{}")]


def test_python_helpers_that_pass_arguments_on(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "client.py": (
            "import requests\n"
            "from typing import NamedTuple\n"
            "class Strict(requests.Session): ...\n"
            "class Client:\n"
            "    def __init__(self, url):\n"
            "        self.url = url\n"
            "        self.session = Strict()\n"
            "    def get_url(self, suffix):\n"
            "        return f'{self.url}/{suffix.lstrip(\"/\")}'\n"
            "    def send(self, method, url, *args, **kwargs):\n"
            "        return self.session.request(method, self.get_url(url), *args, **kwargs)\n"
            "    def post(self, *args, **kwargs):\n"
            "        return self.session.request('POST', *args, **kwargs)\n"
            "class Connected(NamedTuple):\n"
            "    client: Client\n"
            "    team: str\n"
            "def connect() -> Connected: ...\n"
        ),
        "use.py": (
            "from client import Client, connect\n"
            "def one(api: Client, id):\n"
            "    api.send('DELETE', f'/api/users/{id}')\n"
            "    api.post(url='/api/users')\n"
            "def two():\n"
            "    client, team = connect()\n"
            "    client.send('GET', f'api/teams/{team}')\n"
        ),
    })  # fmt: skip
    assert {(c.line, c.method, c.path) for c in found if c.path} == {
        (3, "DELETE", "/api/users/{}"), (4, "POST", "/api/users"), (7, "GET", "/api/teams/{}"),
    }  # fmt: skip


def test_a_function_that_calls_itself_does_not_stop_the_scan(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "a.py": (
            "import httpx\n"
            "def path(x):\n    return path('/a' + x)\n"
            "url = url + '/x'\n"
            "a, b = b, a\n"
            "rows = [*rows, *rows]\n"
            "httpx.get(path('/b'))\nhttpx.get(url)\nhttpx.get(a)\nhttpx.get(rows[0])\n"
        ),
    })  # fmt: skip
    assert len(found) == 4


def test_text_is_not_a_call(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "src/a.ts": (
            "const help = 'POST /v1/store stores a memory';\n"
            "const route = '/v1/store';\n"
            "log('/v1/store'); map.get('/v1/store'); cache.delete('/x');\n"
            "router.push('/v1/store');\n"
            "const t = { url: '/v1/store', method: 'POST' };\n"
        ),
        "b.py": "'''POST /v1/store'''\nd = {}\nd.get('/v1/store')\nos.path.join('/v1/store')\n",
    })  # fmt: skip
    assert found == []


def test_an_address_built_at_run_time_is_reported(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "a.py": (
            "import httpx\n"
            "def call(parts):\n"
            "    httpx.get(build(parts))\n"
            "    httpx.post(f'{BASE_URL}{suffix}')\n"
        ),
    })  # fmt: skip
    assert [(c.line, c.method, c.path, bool(c.missing)) for c in found] == [
        (3, "GET", None, True),
        (4, "POST", None, True),
    ]


def test_keys_in_addresses_are_not_kept(tmp_path: Path) -> None:
    key = "T0000AAAA1"
    token = "a1B2" * 7  # made up, and built here so that secret scanners stay quiet
    found = calls(tmp_path, {
        "a.py": (
            "import requests\n"
            f"requests.post('https://hooks.example.com/services/{key}/{token}?sig={token}')\n"
            f"requests.get('https://api.example.com/bot1234:{token}/send')\n"
        ),
    })  # fmt: skip
    assert token not in repr(found) and key not in repr(found)
    assert {c.path for c in found} == {"/services/{}/{}", "/{}/send"}


def test_gateway_rules(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", {
        "next/package.json": '{"name": "n", "dependencies": {"next": "15"}}',
        "next/next.config.ts": (
            "const API = process.env.API_URL || 'http://localhost:8000';\n"
            "export default { async rewrites() { return [\n"
            "  { source: '/api/:path*', destination: `${API}/v1/:path*` },\n"
            "]; }, async redirects() { return [\n"
            "  { source: '/old', destination: 'https://x.com/new', permanent: true }]; } };\n"
        ),
        "vite/package.json": '{"name": "v"}',
        "vite/vite.config.ts": (
            "export default defineConfig({ server: { proxy: {\n"
            "  '/api': { target: 'http://billing:8000',\n"
            "            rewrite: (path) => path.replace(/^\\/api/, '') },\n"
            "  '/auth': 'http://auth:9000',\n"
            "} } });\n"
        ),
        "vercel.json": (
            '{"rewrites": [{"source": "/x/(.*)", "destination": "https://x.acme.com/$1"}]}'
        ),
    })  # fmt: skip
    stated = b"""
services: {BILLING_URL: acme/billing}
rewrites: [{from: "/api/billing/*", to: "acme/billing:/*"}]
"""
    facts = read_repository(root, hub_file=parse_hub_file(stated))
    rules = {(r.match, tuple(r.base), r.path) for f in facts.files for r in f.rewrites}
    assert rules == {
        ("/api/*", ("env:API_URL", "host:localhost:8000"), "/v1/*"),
        ("/api/*", ("host:billing:8000",), "/*"),
        ("/auth/*", ("host:auth:9000",), "/auth/*"),
        ("/x/*", ("host:x.acme.com",), "/*"),
    }
    assert [(r.match, r.base, r.path) for r in facts.rewrites] == [
        ("/api/billing/*", ["component:acme/billing"], "/*")
    ]
    assert facts.stated_services == {"BILLING_URL": "acme/billing"}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/users/{user_id}/", "/users/{}"),
        ("/users/:id(\\d+)", "/users/{}"),
        ("/users/<int:id>", "/users/{}"),
        ("//a//b", "/a/b"),
        ("/f/{name:path}", "/f/{*}"),
        ("/a/../b", None),
        ("/a b", None),
        ("/v{version}/x", "/v{}/x"),
    ],
)
def test_normal_paths(path: str, expected: str | None) -> None:
    assert normal(path, served=True) == expected


def test_hostile_source_does_not_stop_the_scan(tmp_path: Path) -> None:
    deep = "f(" * 5000 + ")" * 5000
    loop = (
        "a = b\nb = a\nimport requests\nrequests.get(a)\n"
        "def f(): return f()\nrequests.get(f())\n"
    )
    wide = "x = 'a'\n" + "".join(
        f"x{n} = x{n - 1} + x{n - 1}\n" if n else "x0 = x + x\n" for n in range(60)
    )
    found = calls(tmp_path, {
        "deep.py": deep, "deep.ts": deep, "loop.py": loop,
        "wide.py": wide + "import requests\nrequests.get(x59)\n",
        "broken.py": "def (:\n  @@\nimport requests\nrequests.get('http://a/b')\n",
        "self.ts": "export * from './self'; import { q } from './self'; fetch(q);\n",
    })  # fmt: skip
    assert ("GET", "/b", ("host:a",)) in short(found)


def test_reading_twice_gives_the_same(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", {
        "a.ts": "const go = (p) => fetch(p); go('/a'); go('/b');", "b.ts": "fetch('/c');",
    })  # fmt: skip
    assert read_repository(root) == read_repository(root)


def test_this_repositorys_routes_and_calls_are_found() -> None:
    """The counts of the trial in docs/CODE_GRAPH.md. New routes and calls may be added."""
    facts = read_repository(Path(__file__).parents[2], name="here")
    served = {
        (s.method, s.path)
        for f in facts.files if f.component == "core"
        for s in f.serves
    }  # fmt: skip
    assert len(served) >= 26
    reached: dict[str, int] = {}
    for file in facts.files:
        for call in file.calls:
            if (call.method, call.path) in served and "explainer" not in file.path:
                reached[file.path] = reached.get(file.path, 0) + 1
    least = {
        "packages/client/src/index.ts": 26, "packages/vercel/src/index.ts": 4,
        "core/src/arango_memory/mcp/tools.py": 11, "core/src/arango_memory/sim/runner.py": 4,
        "examples/mcp-memory/scenario.py": 1,
    }  # fmt: skip
    assert {path: reached.get(path, 0) >= n for path, n in least.items()} == dict.fromkeys(
        least, True
    )
    # These files only mention routes, in text.
    texts = [f for f in facts.files if f.path.endswith(("lib/explainer.ts", "src/schema.ts"))]
    assert texts and not any(f.calls for f in texts)


def test_typed_contracts(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "contract.ts": (
            "import { oc } from '@orpc/contract'\n"
            "const get = oc.route({ method: 'GET', path: '/users/{id}' }).input(a).output(b)\n"
            "const create = oc.input(a).route({ path: '/users' })\n"
            "export const contract = { users: { byId: { get }, create }, ...others }\n"
            "const others = oc.prefix('/v2').router({ ping: oc.route({ method: 'GET', "
            "path: '/ping' }) })\n"
            "export const second = { others }\n"
        ),
        "client.ts": (
            "import type { ContractRouterClient } from '@orpc/contract'\n"
            "import { contract, second } from './contract'\n"
            "import { createORPCClient } from '@orpc/client'\n"
            "import { createTanstackQueryUtils } from '@orpc/tanstack-query'\n"
            "import { OpenAPILink } from '@orpc/openapi-client/fetch'\n"
            "import { RPCLink } from '@orpc/client/fetch'\n"
            "export type Client = Simple<ContractRouterClient<typeof contract>>\n"
            "const link = new OpenAPILink(contract, { url: () => new URL("
            "process.env.API_URL, location.origin) })\n"
            "export const client: Client = createORPCClient(link)\n"
            "export const query = createTanstackQueryUtils(client)\n"
            "export const other = createORPCClient<ContractRouterClient<typeof second>>(x)\n"
            "export const rpc: Client = createORPCClient(new RPCLink({ url: '/rpc' }))\n"
        ),
        "page.tsx": (
            "import { client, query, other, rpc } from './client'\n"
            "import type { Client } from './client'\n"
            "client.users.byId.get({ id })\n"
            "useMutation(query.users.create.mutationOptions())\n"
            "cache.invalidate(query.users.byId.get.queryKey())\n"
            "other.others.ping()\n"
            "rpc.users.create({})\n"
        ),
        "rest.ts": (
            "import { initContract } from '@ts-rest/core'\n"
            "import { initClient } from '@ts-rest/core'\n"
            "const c = initContract()\n"
            "const teams = c.router({ one: { method: 'GET', path: '/teams/:id', responses } }, "
            "{ pathPrefix: '/v3' })\n"
            "const api = initClient(c.router({ teams }), { baseUrl: 'http://teams:80' })\n"
            "api.teams.one({ params })\n"
        ),
    })  # fmt: skip
    base = ("env:API_URL",)
    assert short(found) == {
        ("GET", "/users/{}", base), ("POST", "/users", base), ("GET", "/v2/ping", ("name:base",)),
        ("GET", "/v3/teams/{}", ("host:teams:80",)),
    }  # fmt: skip
    assert {c.via for c in found} == {"contract"}


def test_contract_client_passed_as_a_parameter(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "a.ts": (
            "import { oc, ContractRouterClient } from '@orpc/contract'\n"
            "const contract = { jobs: { list: oc.route({ method: 'GET', path: '/jobs' }) } }\n"
            "type Client = ContractRouterClient<typeof contract>\n"
            "export function load(client: Client) { return client.jobs.list() }\n"
        ),
    })  # fmt: skip
    assert {(c.method, c.path) for c in found} == {("GET", "/jobs")}


def test_a_whole_address_replaces_the_base(tmp_path: Path) -> None:
    found = calls(tmp_path, {
        "package.json": '{"name": "web"}',
        "a.ts": (
            "const API = 'http://billing:80/api'\n"
            "fetch(`${origin}/${API}/invoices/${id}`)\n"
        ),
    })  # fmt: skip
    assert short(found) == {("GET", "/api/invoices/{}", ("host:billing:80",))}
