"""One address per repository, however it was cloned (docs/CODE_GRAPH.md section 8)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
# Hosts known to treat `Acme/Billing` and `acme/billing` as one repository. Others may not.
_IGNORE_CASE = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"}
_SAME_HOST = {"ssh.github.com:443": "github.com", "altssh.gitlab.com:443": "gitlab.com"}
_SHORT_SSH = re.compile(r"^(?:[^@/\s]+@)?(?P<host>[^:/\s]{2,}|\[[^\]]+\]):(?P<path>(?!//).+)$")


class AddressError(ValueError):
    """The address does not name a repository on a host."""


def ssh_host(alias: str) -> str:
    """The real host behind a nickname in the user's own SSH configuration."""
    if "." in alias or alias.startswith("-"):
        return alias
    try:
        out = subprocess.run(
            ["ssh", "-G", "--", alias], capture_output=True, text=True, timeout=5, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return alias
    for line in out.splitlines():
        if line.startswith("hostname "):
            return line.removeprefix("hostname ").strip()
    return alias


def canonical_address(url: str, *, resolve: Callable[[str], str] = ssh_host) -> str:
    """`host/path`, without scheme, credentials, default port, trailing slash or `.git`."""
    url = url.strip().removeprefix("git+")
    if "://" in url:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            raise AddressError("not a network address")
        try:
            host, port, path = parts.hostname or "", parts.port, parts.path
        except ValueError as exc:
            raise AddressError("the port is not a number") from exc
        is_ssh = scheme == "ssh"
        suffix = f":{port}" if port and port != _DEFAULT_PORTS[scheme] else ""
    elif short := _SHORT_SSH.match(url):
        host, path, suffix, is_ssh = short["host"], short["path"], "", True
    else:
        raise AddressError("not a network address")

    host = (resolve(host) if is_ssh else host).lower()
    host = _SAME_HOST.get(host + suffix, host + suffix)
    path = re.sub(r"/{2,}", "/", path).strip("/").removesuffix(".git").rstrip("/")
    if not host or not path or ".." in path.split("/"):
        raise AddressError("the address has no host or no path")
    if host in _IGNORE_CASE:
        path = path.lower()
    return f"{host}/{path}"
