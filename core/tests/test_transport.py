"""A database call that fails or is slow says so, and which kind of failure it was."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from arango.database import StandardDatabase

from arango_memory.client import ArangoMemoryClient
from arango_memory.config import Settings
from arango_memory.telemetry.logging import logger
from arango_memory.transport import CursorBatchLost, ObservedHTTPClient, _query_of


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[Any] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def named(self, message: str) -> list[Any]:
        return [r for r in self.records if r.getMessage() == message]


@pytest.fixture
def logs() -> Iterator[_Records]:
    handler = _Records()
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


@pytest.fixture
def server() -> Iterator[Callable[..., str]]:
    """Starts a server that treats each accepted connection with `handle`."""
    sockets: list[socket.socket] = []

    def start(handle: Callable[[socket.socket], None]) -> str:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(20)
        sockets.append(listener)

        def accept() -> None:
            while True:
                try:
                    conn = listener.accept()[0]
                except OSError:
                    return
                sockets.append(conn)
                threading.Thread(target=handle, args=(conn,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield start
    for sock in sockets:
        sock.close()


def _db(url: str, **more: Any) -> StandardDatabase:
    client = ArangoMemoryClient(Settings(arango_url=url, arango_db="x", **more))
    return client.database("x")


def test_no_answer_is_logged_as_a_read_timeout_with_the_query(
    server: Callable[..., str], logs: _Records
) -> None:
    url = server(lambda conn: None)
    with pytest.raises(Exception, match="timed out"):
        _db(url, arango_request_timeout=1).aql.execute(
            "FOR d IN\n   memories RETURN @secret", bind_vars={"secret": "do-not-log"})
    (failed,) = logs.named("database call failed")
    assert failed.reason == "ReadTimeout" and failed.seconds >= 1
    assert (failed.method, failed.path) == ("POST", "/_db/x/_api/cursor")
    assert failed.query == "FOR d IN memories RETURN @secret"
    assert "do-not-log" not in json.dumps({k: str(v) for k, v in vars(failed).items()})


def test_a_get_that_gets_no_answer_is_a_read_timeout_too(
    server: Callable[..., str], logs: _Records
) -> None:
    """requests reports this one as a ConnectionError."""
    url = server(lambda conn: None)
    http = ObservedHTTPClient(request_timeout=0.5, connect_timeout=1, slow_seconds=0,
                              retry_attempts=0)
    with pytest.raises(requests.ConnectionError):
        http.send_request(http.create_session(url), "get", url)
    (failed,) = logs.named("database call failed")
    assert failed.reason == "ReadTimeout"


def test_a_broken_connection_is_logged_even_though_the_call_is_sent_again(
    server: Callable[..., str], logs: _Records
) -> None:
    """python-arango retries these without a word."""
    seen: list[int] = []

    def drop_first(conn: socket.socket) -> None:
        conn.recv(65536)
        seen.append(1)
        if len(seen) == 1:
            conn.close()
            return
        body = b'{"result":[1],"hasMore":false,"error":false,"code":201}'
        conn.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n%s" % (len(body), body))

    assert list(_db(server(drop_first)).aql.execute("RETURN 1")) == [1]  # type: ignore[arg-type]
    (failed,) = logs.named("database call failed")
    assert failed.reason == "ConnectionError" and len(seen) == 2
    assert failed.cause in ("RemoteDisconnected", "ConnectionResetError")  # depends on timing
    assert "127.0.0.1" not in str(vars(failed))


def test_a_request_that_cannot_be_sent_gives_up_at_the_connect_timeout(
    server: Callable[..., str], logs: _Records
) -> None:
    """urllib3 applies the connect timeout until the request has gone out."""
    url = server(lambda conn: None)  # accepts, never reads
    http = ObservedHTTPClient(request_timeout=30, connect_timeout=1, slow_seconds=0)
    started = time.perf_counter()
    with pytest.raises(requests.ConnectionError):
        http.send_request(requests.Session(), "post", url, data=b"x" * 50_000_000)
    assert time.perf_counter() - started < 10
    (failed,) = logs.named("database call failed")
    assert (failed.reason, failed.cause) == ("ConnectionError", "TimeoutError")


@pytest.mark.parametrize("allow_retry", [False, True])
def test_a_lost_cursor_batch_is_never_skipped(
    db: StandardDatabase, settings: Settings, server: Callable[..., str], logs: _Records,
    allow_retry: bool,
) -> None:
    """The database answers, then the connection drops before the answer arrives."""
    target = urlsplit(settings.arango_url)
    dropped: list[int] = []

    def proxy(client: socket.socket) -> None:
        upstream = socket.create_connection((target.hostname, target.port or 8529))
        drop = threading.Event()

        def answers() -> None:
            with contextlib.suppress(OSError):
                while data := upstream.recv(1 << 20):
                    if drop.is_set():
                        client.shutdown(socket.SHUT_RDWR)
                        return
                    client.sendall(data)

        threading.Thread(target=answers, daemon=True).start()
        with contextlib.suppress(OSError):
            while data := client.recv(1 << 20):
                if not dropped and b"/_api/cursor/" in data.split(b"\r\n", 1)[0]:
                    dropped.append(1)
                    drop.set()
                upstream.sendall(data)

    through = settings.model_copy(update={"arango_url": server(proxy)})
    via = ArangoMemoryClient(through).database(db.name)
    cursor = via.aql.execute("FOR i IN 1..30 RETURN i", batch_size=10, allow_retry=allow_retry)
    if allow_retry:
        assert list(cursor) == list(range(1, 31))  # type: ignore[arg-type]
    else:
        with pytest.raises(CursorBatchLost):
            list(cursor)  # type: ignore[arg-type]
    assert dropped and logs.named("database call failed")


def _answer(conn: socket.socket) -> bool:
    """Reads one whole request (head and body can arrive apart) and answers it."""
    data = b""
    while True:
        head, split, body = data.partition(b"\r\n\r\n")
        if split:
            lengths = [line for line in head.lower().split(b"\r\n")
                       if line.startswith(b"content-length:")]
            if len(body) >= int(lengths[0].split(b":")[1]) if lengths else True:
                break
        if not (more := conn.recv(65536)):
            return False
        data += more
    reply = b'{"result":[],"hasMore":false,"error":false,"code":201}'
    conn.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                 b"Content-Length: %d\r\n\r\n%s" % (len(reply), reply))
    return True


@pytest.mark.parametrize("max_idle, opened", [(0.2, 2), (30, 1), (0, 1)])
def test_a_connection_that_has_sat_idle_is_not_reused(
    server: Callable[..., str], logs: _Records, max_idle: float, opened: int
) -> None:
    connections: list[int] = []

    def answer(conn: socket.socket) -> None:
        connections.append(1)
        with contextlib.suppress(OSError):
            while _answer(conn):
                pass

    db = _db(server(answer), arango_max_idle_seconds=max_idle)
    for pause in (0, 0.4, 0):
        time.sleep(pause)
        list(db.aql.execute("RETURN 1"))  # type: ignore[arg-type]
    assert len(connections) == opened  # the third call reuses the one just used
    assert not logs.records


def test_a_connection_that_went_silent_while_idle_is_replaced(
    server: Callable[..., str], logs: _Records
) -> None:
    """Nothing says it is dead: a request on it would hang until a timeout."""
    connections: list[int] = []

    def answer_once(conn: socket.socket) -> None:
        connections.append(1)
        _answer(conn)

    db = _db(server(answer_once), arango_max_idle_seconds=0.2, arango_request_timeout=3)
    list(db.aql.execute("RETURN 1"))  # type: ignore[arg-type]
    time.sleep(0.4)
    started = time.perf_counter()
    list(db.aql.execute("RETURN 2"))  # type: ignore[arg-type]
    assert time.perf_counter() - started < 1 and len(connections) == 2 and not logs.records


@pytest.mark.skipif(not hasattr(socket, "TCP_USER_TIMEOUT"), reason="Linux only")
@pytest.mark.parametrize("silent, sent_again", [(1, True), (0, False)])
def test_a_connection_that_goes_silent_in_use_is_given_up_and_the_write_sent_again(
    logs: _Records, silent: float, sent_again: bool
) -> None:
    """The first connection stops taking in data, so what was sent stays unacknowledged, as when
    the far end is gone."""
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        opened: list[socket.socket] = []

        def accept() -> None:
            with contextlib.suppress(OSError):
                while True:
                    opened.append(listener.accept()[0])
                    if len(opened) > 1:
                        _answer(opened[-1])

        threading.Thread(target=accept, daemon=True).start()
        db = _db(f"http://127.0.0.1:{listener.getsockname()[1]}",
                 arango_silent_seconds=silent, arango_request_timeout=6)

        def call() -> list[Any]:
            return list(db.aql.execute(  # type: ignore[arg-type]
                "RETURN 1", bind_vars={"x": "x" * 200_000}))

        started = time.perf_counter()
        if sent_again:
            assert call() == []
            assert time.perf_counter() - started < 5 and len(opened) == 2
        else:
            with pytest.raises(requests.ReadTimeout):
                call()
        (failed,) = logs.named("database call failed")
        assert (failed.reason, failed.cause) == (
            ("ConnectionError", "ConnectionSilent") if sent_again
            else ("ReadTimeout", "TimeoutError"))
        for conn in opened:
            conn.close()


@pytest.mark.parametrize("number, raised", [
    (errno.ETIMEDOUT, requests.ConnectionError), (None, requests.ReadTimeout)])
def test_only_a_given_up_connection_counts_as_broken(
    number: int | None, raised: type[Exception]
) -> None:
    """Both are a `TimeoutError`; a late answer has no error number and is not sent again."""
    class _Session:
        def request(self, **kwargs: Any) -> Any:
            try:
                raise TimeoutError(number, "x") if number else TimeoutError("timed out")
            except TimeoutError as exc:
                raise requests.ReadTimeout("x") from exc

    http = ObservedHTTPClient(request_timeout=1, connect_timeout=1, slow_seconds=0)
    for path in ("/_api/document/c", "/_api/cursor/1"):
        with pytest.raises(Exception) as caught:  # noqa: PT011
            http.send_request(_Session(), "post", "http://h" + path)  # type: ignore[arg-type]
        batch = path.endswith("1") and number is not None
        assert caught.type is (CursorBatchLost if batch else raised)


def test_only_unsent_or_repeatable_requests_are_left_to_be_resent() -> None:
    http = ObservedHTTPClient(request_timeout=1, connect_timeout=1, slow_seconds=0)

    def raised(error: type[Exception], method: str, path: str) -> type[BaseException]:
        class _Session:
            def request(self, **kwargs: Any) -> Any:
                raise error("x")

        with pytest.raises(Exception) as caught:  # noqa: PT011
            http.send_request(_Session(), method, "http://h" + path)  # type: ignore[arg-type]
        return caught.type

    broken, unsent = requests.ConnectionError, requests.ConnectTimeout
    assert raised(broken, "post", "/_db/x/_api/cursor/123") is CursorBatchLost
    assert raised(broken, "post", "/_db/x/_api/cursor/123/2") is broken  # allow_retry
    assert raised(broken, "post", "/_db/x/_api/cursor") is broken
    assert raised(broken, "delete", "/_db/x/_api/cursor/123") is broken
    assert raised(unsent, "post", "/_db/x/_api/cursor/123") is unsent
    session = http.create_session("http://h")
    assert all(a.max_retries.other == 0 for a in session.adapters.values())  # type: ignore[attr-defined]


def test_a_slow_call_is_logged(server: Callable[..., str], logs: _Records) -> None:
    def slow(conn: socket.socket) -> None:
        conn.recv(65536)
        time.sleep(0.3)
        body = b'{"result":[],"hasMore":false,"error":false,"code":201}'
        conn.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n%s" % (len(body), body))

    list(_db(server(slow), arango_slow_call_seconds=0.2).aql.execute("RETURN 2"))  # type: ignore[arg-type]
    (slow_call,) = logs.named("slow database call")
    assert slow_call.seconds >= 0.3 and slow_call.status == 201 and slow_call.query == "RETURN 2"
    assert not logs.named("database call failed")


def test_connecting_has_its_own_shorter_timeout() -> None:
    http = ObservedHTTPClient(request_timeout=60, connect_timeout=5, slow_seconds=5)
    seen: list[Any] = []

    class _Session:
        def request(self, **kwargs: Any) -> Any:
            seen.append(kwargs["timeout"])
            raise ConnectionError("stop")

    with pytest.raises(ConnectionError):
        http.send_request(_Session(), "get", "http://h/_api/version")  # type: ignore[arg-type]
    assert seen == [(5, 60)]
    assert ObservedHTTPClient(request_timeout=3, connect_timeout=5, slow_seconds=0
                              ).connect_timeout == 3


def test_real_calls_pass_through_quietly(db: StandardDatabase, logs: _Records) -> None:
    assert list(db.aql.execute("RETURN 1")) == [1]  # type: ignore[arg-type]
    assert not logs.records


def test_only_cursor_calls_carry_a_query() -> None:
    assert _query_of("/_db/x/_api/document/c", '{"query": "no"}') is None
    assert _query_of("/_db/x/_api/cursor", b"compressed") is None
    assert _query_of("/_db/x/_api/cursor", "not json") is None
    assert len(_query_of("/_db/x/_api/cursor", json.dumps({"query": "R " * 200})) or "") == 120
