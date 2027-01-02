"""Draws the call sites that are mapped by hand.

It uses plain text search and never the scanner, so the scanner cannot choose its own test.

    python -I eval/sample.py CHECKOUTS    prints group, number of sites, and place
"""

from __future__ import annotations

import random
import re
import subprocess
import sys
from pathlib import Path

SEED = 20270101
_SKIP = re.compile(
    r"(^|/)(node_modules|tests?|__tests__|__mocks__|e2e|cypress|stories|scripts|fixtures|dist"
    r"|examples)/|\.(test|spec|stories)\.|/test_|conftest"
)
_TS = (".ts", ".tsx", ".js", ".jsx")
_PY = (".py",)
_VERB = r"(get|post|put|patch|delete|request)(<.*>)?\("
_UPPER = r"\.(GET|POST|PUT|PATCH|DELETE)\(|\bfetch\("

# Group: repository, folders, file endings, pattern, how many to draw.
GROUPS: dict[str, tuple[str, list[str], tuple[str, ...], str, int]] = {
    "plane-web": ("plane", ["apps/web", "apps/admin", "apps/space"], _TS,
                  rf"this\.{_VERB}|\bfetch\(|axios", 25),
    "plane-services": ("plane", ["packages"], _TS, rf"this\.{_VERB}|\bfetch\(", 15),
    "plane-live": ("plane", ["apps/live"], _TS, rf"this\.{_VERB}|\bfetch\(", 8),
    "plane-mcp": ("plane", ["apps/mcp"], _PY, rf"client\.{_VERB}", 15),
    "plane-api": ("plane", ["apps/api"], _PY, rf"(requests|httpx)\.{_VERB}", 5),
    "polar-web": ("polar", ["clients/apps/web"], _TS, _UPPER, 35),
    "polar-other": ("polar", ["clients/apps/app", "clients/apps/mcp", "clients/apps/orbit",
                              "clients/packages", "clients/adapters"], _TS, _UPPER, 15),
    "polar-py": ("polar", ["server/polar", "sdk", "dev", "lambda"], _PY,
                 rf"(client|requests|httpx)\.{_VERB}", 10),
    "ls-sdk": ("label-studio-sdk", ["src"], _PY, r"httpx_client\.(request|stream)\(", 25),
    "ls-legacy": ("label-studio-sdk", ["src"], _PY, rf"make_request\(|requests\.{_VERB}", 15),
    "ls-web": ("label-studio", ["web"], _TS, r"\bfetch\(|callApi\(", 25),
    "ls-server": ("label-studio", ["label_studio"], _PY,
                  rf"(requests|session)\.{_VERB}|self\._(get|post|request)\("
                  r"|ssrf_safe_(get|post)\(", 20),
    "ls-ml": ("label-studio-ml-backend", ["label_studio_ml"], _PY, rf"requests\.{_VERB}", 5),
    # Dify mostly calls through typed contracts: `consoleQuery.apps.byAppId.get.queryOptions()`.
    "dify-web": ("dify", ["web"], _TS,
                 r"\b\w+(Query|Client)(\.\w+)+\.(get|post|put|patch|delete)\b|\bfetch\("
                 r"|(?<![.\w])(get|post|put|patch|del|upload|sse\w+|\w+(Public|Marketplace))"
                 r"(<.*>)?\(\s*[`'\"/]", 30),
    "dify-clients": ("dify", ["cli", "sdks/nodejs-client"], _TS,
                     r"\bfetch\(|\.(request|requestRaw|requestStream|requestBinaryStream)(<.*>)?\(",
                     10),
    "dify-agent": ("dify", ["dify-agent/src"], _PY, rf"client\.({_VERB}|stream\()", 10),
    "dify-api": ("dify", ["api"], _PY, rf"(client|requests|httpx|ssrf_proxy)\.{_VERB}", 10),
    # Flagsmith's web app mostly states calls as `query: () => ({ url: "…" })`.
    "fs-web": ("flagsmith", ["frontend"], _TS,
               r"\burl: *(?!string)|\bdata\.(get|post|put|patch|delete)\(|\bfetch\(", 40),
    "fs-js": ("flagsmith-js-client", ["."], _TS, r"[fF]etch\(|getJSON\(", 10),
    "fs-node": ("flagsmith-nodejs-client", ["."], _TS, r"[fF]etch\(", 10),
    "fs-python": ("flagsmith-python-client", ["flagsmith"], _PY,
                  rf"(session|requests)\.{_VERB}|_get_json_response\(", 10),
    "fs-edge": ("edge-proxy", ["src"], _PY, rf"client\.{_VERB}", 5),
    "fs-mcp": ("flagsmith", ["mcp"], _PY, rf"client\.{_VERB}", 5),
    "fs-common": ("flagsmith-common", ["src"], _PY, rf"(session|requests)\.{_VERB}", 5),
    "fs-api": ("flagsmith", ["api"], _PY, rf"(session|requests)\.{_VERB}", 8),
}  # fmt: skip


def sites(
    checkouts: Path, repository: str, folders: list[str], endings: tuple[str, ...], pattern: str
) -> list[tuple[str, int]]:
    root = checkouts / repository
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--", *folders],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    found = []
    for path in listed.splitlines():
        if not path.endswith(endings) or _SKIP.search(path):
            continue
        for number, line in enumerate(
            (root / path).read_text(errors="replace").splitlines(), 1
        ):  # fmt: skip
            if re.search(pattern, line) and not line.strip().startswith(("*", "//", "#")):
                found.append((path, number))
    return found


def main() -> None:
    checkouts = Path(sys.argv[1])
    chance = random.Random(SEED)
    for group, (repository, folders, endings, pattern, wanted) in GROUPS.items():
        every = sites(checkouts, repository, folders, endings, pattern)
        for path, line in sorted(chance.sample(every, min(wanted, len(every)))):
            print(f"{group}\t{len(every)}\t{repository}:{path}:{line}")


if __name__ == "__main__":
    main()
