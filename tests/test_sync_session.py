"""M8 sync Session: facade over AsyncSession with a dedicated event loop.

Mirrors a slice of the M5/M6 coverage to confirm the wrapper preserves
read, write, and identity-map semantics. Plus the lifecycle guarantees
(closes the loop, refuses to construct inside a running loop, exits cleanly).
"""

from __future__ import annotations

import asyncio
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from stint import (
    AsyncSession,
    PartialCommitError,
    PATAuth,
    Session,
    StateFile,
    create_engine,
    select,
)
from stint.engine import Engine
from stint.query.sync import _connection_bound_loop, _pool_bound_loop
from stint.state.file import (
    CustomFieldMapping,
    ProjectMapping,
    SimpleMapping,
)

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _platform_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(
        id="customfield_10042",
        options={"S1": "100", "S2": "101", "S3": "102", "S4": "103"},
    )
    state.custom_fields["bug_root_cause"] = CustomFieldMapping(id="customfield_10043")
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    state.projects["SEC"] = ProjectMapping(id="proj-1", key="SEC")
    return state


# ── Lifecycle ────────────────────────────────────────────────────────
def test_session_refuses_inside_running_loop():
    """Constructing Session under an active loop must raise — the wrapper
    can't drive its private loop from inside another one."""

    async def _inner():
        with pytest.raises(RuntimeError, match="running event loop"):
            Session(_cloud_engine(), _platform_state())

    asyncio.run(_inner())


def test_session_context_manager_closes_loop():
    engine = _cloud_engine()
    with Session(engine, _platform_state()) as session:
        assert not session._closed
    assert session._closed
    assert session._loop.is_closed()


def test_session_close_is_idempotent():
    engine = _cloud_engine()
    session = Session(engine, _platform_state())
    session.close()
    session.close()  # must not raise
    assert session._loop.is_closed()


def test_session_close_engine_false_keeps_engine_open():
    engine = _cloud_engine()
    session = Session(engine, _platform_state(), close_engine=False)
    session.close()
    # Engine's underlying http client should still be usable; close it now.
    assert not engine.client._client.is_closed
    asyncio.run(engine.close())


def test_session_after_close_engine_false_gives_a_clear_error():
    """L12: the pool is bound to the closed private loop; further sync
    Sessions used to raise ``RuntimeError: Event loop is closed`` from
    inside httpx — now they get a precise message instead."""
    engine = _cloud_engine()
    session = Session(engine, _platform_state(), close_engine=False)
    session.close()
    with pytest.raises(RuntimeError, match="close_engine=False"):
        Session(engine, _platform_state())
    asyncio.run(engine.close())


# ── Reads ────────────────────────────────────────────────────────────
@respx.mock
def test_session_get_returns_hydrated_instance():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-7").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-7",
                "fields": {
                    "summary": "specific bug",
                    "reporter": {"name": "alice"},
                    "customfield_10042": {"value": "S3"},
                },
            },
        )
    )
    with Session(_cloud_engine(), _platform_state()) as session:
        bug = session.get(p.Bug, "PLAT-7")

    assert bug is not None
    assert bug.key == "PLAT-7"
    assert bug.severity == "S3"


@respx.mock
def test_session_get_returns_none_on_404():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/MISSING-1").mock(return_value=httpx.Response(404))
    with Session(_cloud_engine(), _platform_state()) as session:
        assert session.get(p.Bug, "MISSING-1") is None


@respx.mock
def test_session_scalars_round_trip():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={
                "issues": [
                    {
                        "key": "PLAT-1",
                        "fields": {
                            "summary": "s",
                            "reporter": {"accountId": "acc-1"},
                            "customfield_10042": {"value": "S1"},
                        },
                    }
                ],
            },
        )
    )
    with Session(_cloud_engine(), _platform_state()) as session:
        results = session.scalars(select(p.Bug).where(p.Bug.c.severity == "S1"))

    assert len(results) == 1
    assert results[0].key == "PLAT-1"
    assert results[0].severity == "S1"


@respx.mock
def test_session_identity_map_preserved():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "x",
                    "reporter": {"name": "alice"},
                    "customfield_10042": {"value": "S1"},
                },
            },
        )
    )
    with Session(_cloud_engine(), _platform_state()) as session:
        first = session.get(p.Bug, "PLAT-1")
        second = session.get(p.Bug, "PLAT-1")

    assert first is second
    assert respx.calls.call_count == 1


# ── Writes ───────────────────────────────────────────────────────────
@respx.mock
def test_session_add_and_commit_inserts_issue():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "10000", "key": "PLAT-100"}))
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-100").mock(return_value=httpx.Response(204))
    bug = p.Bug(summary="boom", reporter="alice", severity="S2")
    with Session(_cloud_engine(), _platform_state()) as session:
        session.add(bug)
        results = session.commit()

    assert bug.key == "PLAT-100"
    assert [r.operation for r in results] == ["insert", "update"]
    assert all(r.success for r in results)


@respx.mock
def test_session_dirty_update_commits_only_changed_fields():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "PLAT-1",
                "fields": {
                    "summary": "original",
                    "reporter": {"name": "alice"},
                    "customfield_10042": {"value": "S3"},
                },
            },
        )
    )
    put_route = respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    with Session(_cloud_engine(), _platform_state()) as session:
        bug = session.get(p.Bug, "PLAT-1")
        assert bug is not None
        bug.severity = "S1"
        session.commit()

    assert put_route.called
    body = put_route.calls.last.request.content
    # Only the severity custom field should appear in the PUT body.
    assert b"customfield_10042" in body
    assert b"summary" not in body


@respx.mock
def test_session_partial_commit_raises():
    import examples.company_managed.platform_schema as p

    # First insert succeeds, second fails with 400.
    respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(
        return_value=httpx.Response(
            201,
            json={
                "issues": [{"id": "1", "key": "PLAT-1"}],
                "errors": [
                    {
                        "status": 400,
                        "elementErrors": {"errorMessages": [], "errors": {"summary": "required"}},
                        "failedElementNumber": 1,
                    }
                ],
            },
        )
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    ok = p.Bug(summary="good", reporter="alice", severity="S1")
    bad = p.Bug(summary="also good", reporter="alice", severity="S2")
    with Session(_cloud_engine(), _platform_state()) as session:
        session.add(ok)
        session.add(bad)
        with pytest.raises(PartialCommitError) as exc:
            session.commit()

    err = exc.value
    assert [r.operation for r in err.successes] == ["insert", "update"]
    assert len(err.failures) == 1
    assert ok.key == "PLAT-1"  # first insert did commit


# ── Engine closed / bound-loop guards ────────────────────────────────
def test_session_refuses_a_closed_engine():
    engine = _cloud_engine()
    asyncio.run(engine.close())
    with pytest.raises(RuntimeError, match="HTTP client is closed"):
        Session(engine, _platform_state())


def test_session_methods_refuse_after_close():
    import examples.company_managed.platform_schema as p

    engine = _cloud_engine()
    session = Session(engine, _platform_state())
    session.close()
    bug = p.Bug(summary="boom", reporter="alice", severity="S1")
    with pytest.raises(RuntimeError, match="Session is closed"):
        session.get_raw("PLAT-1")
    with pytest.raises(RuntimeError, match="Session is closed"):
        session.add(bug)
    with pytest.raises(RuntimeError, match="Session is closed"):
        session.delete(p.Bug(key="PLAT-1", summary="boom", reporter="alice", severity="S1"))


def _http_pool(engine: Engine) -> Any:
    pool_attr = "_pool"
    return getattr(engine.client._client._transport, pool_attr)


def _fake_pooled_connection(loop: asyncio.AbstractEventLoop | None) -> SimpleNamespace:
    transport = SimpleNamespace(_loop=loop)
    return SimpleNamespace(
        _connection=SimpleNamespace(_network_stream=SimpleNamespace(_stream=SimpleNamespace(_transport=transport)))
    )


def test_connection_bound_loop_returns_none_for_incomplete_shapes():
    assert _connection_bound_loop(object()) is None
    assert _connection_bound_loop(SimpleNamespace(_connection=SimpleNamespace())) is None
    assert (
        _connection_bound_loop(SimpleNamespace(_connection=SimpleNamespace(_network_stream=SimpleNamespace()))) is None
    )
    assert (
        _connection_bound_loop(
            SimpleNamespace(_connection=SimpleNamespace(_network_stream=SimpleNamespace(_stream=SimpleNamespace())))
        )
        is None
    )
    assert _connection_bound_loop(_fake_pooled_connection(None)) is None
    stray = SimpleNamespace(
        _connection=SimpleNamespace(
            _network_stream=SimpleNamespace(_stream=SimpleNamespace(_transport=SimpleNamespace(_loop="not-a-loop")))
        )
    )
    assert _connection_bound_loop(stray) is None


def test_pool_bound_loop_skips_connections_without_a_loop():
    engine = _cloud_engine()
    connections = _http_pool(engine)._connections
    connections.append(object())
    loop = asyncio.new_event_loop()
    try:
        connections.append(_fake_pooled_connection(loop))
        assert _pool_bound_loop(engine) is loop
        connections.clear()
        assert _pool_bound_loop(engine) is None
    finally:
        loop.close()
        asyncio.run(engine.close())


def test_pool_bound_loop_returns_none_without_a_pool():
    engine = SimpleNamespace(client=SimpleNamespace(_client=SimpleNamespace(_transport=SimpleNamespace())))
    assert _pool_bound_loop(engine) is None


def test_session_refuses_pool_bound_to_another_open_loop():
    engine = _cloud_engine()
    loop = asyncio.new_event_loop()
    _http_pool(engine)._connections.append(_fake_pooled_connection(loop))
    try:
        with pytest.raises(RuntimeError, match="still running"):
            Session(engine, _platform_state())
    finally:
        _http_pool(engine)._connections.clear()
        loop.close()
        asyncio.run(engine.close())


def test_session_refuses_pool_bound_to_a_closed_loop():
    engine = _cloud_engine()
    loop = asyncio.new_event_loop()
    loop.close()
    _http_pool(engine)._connections.append(_fake_pooled_connection(loop))
    try:
        with pytest.raises(RuntimeError, match="event loop that is closed"):
            Session(engine, _platform_state())
    finally:
        _http_pool(engine)._connections.clear()
        asyncio.run(engine.close())


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = b'{"key":"PLAT-1","fields":{"summary":"x"}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def test_session_refuses_engine_left_bound_by_async_session():
    """Keep-alive connections from AsyncSession stay on that loop. After
    asyncio.run closes it, a new Session must refuse instead of failing
    later with ``Event loop is closed``."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    engine = create_engine(f"jira_cloud+{base}", auth=PATAuth("tok"))
    state = StateFile(env="dev", jira_url=base)

    async def _read() -> None:
        async with AsyncSession(engine, state) as session:
            await session.get_raw("PLAT-1")

    try:
        asyncio.run(_read())
        with pytest.raises(RuntimeError, match="connection pool is bound"):
            Session(engine, state)
    finally:
        httpd.shutdown()
        thread.join(timeout=2)
        # The pooled sockets still belong to the closed asyncio.run loop, so
        # engine.close() cannot aclose them. Drop the bookkeeping instead.
        _http_pool(engine)._connections.clear()
        engine.client.close_sync()


# ── Parity with AsyncSession ─────────────────────────────────────────
@respx.mock
def test_session_get_fresh_bypasses_identity_map():
    import examples.company_managed.platform_schema as p

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "summary": "first",
                        "reporter": {"accountId": "acc-1"},
                        "customfield_10042": {"value": "S1"},
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "summary": "changed elsewhere",
                        "reporter": {"accountId": "acc-1"},
                        "customfield_10042": {"value": "S1"},
                    },
                },
            ),
        ]
    )
    with Session(_cloud_engine(), _platform_state()) as session:
        cached = session.get(p.Bug, "PLAT-1")
        fresh = session.get(p.Bug, "PLAT-1", fresh=True)
    assert fresh is cached
    assert fresh is not None
    assert fresh.summary == "changed elsewhere"


@respx.mock
def test_session_transitions_comments_changelog_attachments_and_links(tmp_path):
    csv_file = tmp_path / "export.csv"
    csv_file.write_bytes(b"record,status\n1,open\n")
    transitions = {
        "transitions": [
            {"id": "11", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}},
        ]
    }
    comment = {
        "id": "10001",
        "author": {"accountId": "acc-1", "displayName": "automation bot"},
        "created": "2026-11-23T10:00:00.000+0000",
        "body": {
            "type": "doc",
            "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": "ok"}]}],
        },
    }
    changelog = {
        "values": [
            {
                "id": "10000",
                "author": {"accountId": "acc-1", "displayName": "alice"},
                "created": "2026-11-23T09:00:00.000+0000",
                "items": [
                    {
                        "field": "status",
                        "fieldtype": "jira",
                        "from": "1",
                        "fromString": "To Do",
                        "to": "2",
                        "toString": "Done",
                    }
                ],
            }
        ],
        "startAt": 0,
        "total": 1,
        "isLast": True,
    }
    attachment = {
        "id": "20001",
        "filename": "export.csv",
        "size": 42,
        "created": "2026-11-23T10:00:00.000+0000",
        "content": f"{BASE}/rest/api/3/attachment/content/20001",
    }

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1/transitions").mock(return_value=httpx.Response(200, json=transitions))
    respx.post(f"{CLOUD_ROOT}/issue/PLAT-1/transitions").mock(return_value=httpx.Response(204))
    respx.post(f"{CLOUD_ROOT}/issue/PLAT-1/comment").mock(return_value=httpx.Response(201, json=comment))
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1/comment").mock(
        return_value=httpx.Response(200, json={"comments": [comment], "startAt": 0, "total": 1, "isLast": True})
    )
    delete_comment = respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1/comment/10001").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1/changelog").mock(return_value=httpx.Response(200, json=changelog))
    respx.post(f"{CLOUD_ROOT}/issue/PLAT-1/attachments").mock(return_value=httpx.Response(200, json=attachment))
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        side_effect=[
            httpx.Response(200, json={"key": "PLAT-1", "fields": {"attachment": [attachment]}}),
            httpx.Response(200, json={"key": "PLAT-1", "fields": {"issuelinks": []}}),
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "issuelinks": [
                            {
                                "id": "10000",
                                "type": {"name": "Blocks"},
                                "outwardIssue": {"key": "PLAT-2"},
                            }
                        ]
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "key": "PLAT-1",
                    "fields": {
                        "attachment": [
                            attachment,
                            {**attachment, "id": "20002", "filename": "log.txt"},
                        ]
                    },
                },
            ),
        ]
    )
    respx.get(f"{CLOUD_ROOT}/attachment/content/20001").mock(return_value=httpx.Response(200, content=b"csv-bytes"))
    delete_attachment = respx.delete(f"{CLOUD_ROOT}/attachment/20001").mock(return_value=httpx.Response(204))
    respx.post(f"{CLOUD_ROOT}/issueLink").mock(return_value=httpx.Response(201))
    unlink = respx.delete(f"{CLOUD_ROOT}/issueLink/10000").mock(return_value=httpx.Response(204))

    with Session(_cloud_engine(), _platform_state()) as session:
        available = session.available_transitions("PLAT-1")
        session.transition("PLAT-1", to_status="Done")
        posted = session.add_comment("PLAT-1", "ok")
        listed = session.comments("PLAT-1")
        session.delete_comment("PLAT-1", "10001")
        changes = session.changelog("PLAT-1")
        uploaded = session.attach("PLAT-1", csv_file)
        files = session.attachments("PLAT-1")
        data = session.download_attachment("20001")
        session.link("PLAT-1", "PLAT-2", link_type="Blocks")
        links = session.links("PLAT-1")
        session.unlink("10000")
        replaced = session.replace_attachment("PLAT-1", csv_file)
        session.delete_attachment("20001")

    assert available[0].to_status == "Done"
    assert posted.body_text == "ok"
    assert listed[0].id == "10001"
    assert delete_comment.called
    assert changes[0].to_value == "Done"
    assert uploaded.filename == "export.csv"
    assert files[0].id == "20001"
    assert data == b"csv-bytes"
    assert links[0].other_key == "PLAT-2"
    assert unlink.called
    assert replaced.id == "20001"
    assert delete_attachment.called
