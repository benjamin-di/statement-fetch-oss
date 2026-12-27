"""Loopback HTTP wire tests for archive delivery v2 contract and receipt lookup."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import pytest

from statement_fetch.archives import delivery
from statement_fetch.archives.acquisition import key
from statement_fetch.archives.delivery import Destination, send
from statement_fetch.demo import DEMO_PDF
from statement_fetch.sinks.accounts_library import MAX_UPLOAD_BYTES

TOKEN = "t" * 40


def _row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        sid="a" * 64,
        record_id="b" * 64,
        component_id="c" * 64,
        restricted=0,
        account_ref="",
        digest=hashlib.sha256(DEMO_PDF).hexdigest(),
        size=len(DEMO_PDF),
    )
    base.update(overrides)
    return base


def _ack(env: dict[str, Any], disposition: str, **overrides: Any) -> dict[str, Any]:
    out = {
        k: env[k]
        for k in ("schema_version", "delivery_id", "actor", "ledger_id", "sha256")
    }
    out["disposition"] = disposition
    out.update(overrides)
    return out


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, Any], bytes, str]:
    msg = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\n\n".encode() + body
    )
    field_part, file_part = list(msg.iter_parts())
    env = json.loads(field_part.get_payload(decode=True))
    file_bytes = file_part.get_payload(decode=True)
    filename = file_part.get_filename() or ""
    return env, file_bytes, filename


@contextmanager
def _loopback_server(handler_fn):
    calls: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            ctype = self.headers.get("Content-Type", "")
            auth = self.headers.get("Authorization", "")
            req_info: dict[str, Any] = {
                "path": self.path,
                "content_type": ctype,
                "authorization": auth,
                "raw": raw,
            }
            if ctype.startswith("application/json"):
                req_info["json"] = json.loads(raw)
            elif ctype.startswith("multipart/form-data"):
                env, file_bytes, filename = _parse_multipart(ctype, raw)
                req_info["envelope"] = env
                req_info["file_bytes"] = file_bytes
                req_info["filename"] = filename
            calls.append(req_info)
            status, payload, extra_headers = handler_fn(req_info, len(calls))
            if status is None:
                self.close_connection = True
                return
            self.send_response(status)
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.end_headers()
            if payload is not None:
                self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join()


def test_destination_accepts_v1_and_v2_urls_and_preserves_canonical_v1_id():
    base = "https://archive.example.invalid"
    expected_id = key(
        "destination", f"{base}/internal/ingest/archive/v1", "alice", "financial"
    )
    variants = [
        base,
        f"{base}/internal/ingest",
        f"{base}/internal/ingest/archive/v1",
        f"{base}/internal/ingest/archive/v2",
        f"{base}/internal/ingest/archive/v2/",
    ]
    dests = [Destination(url, "alice", "financial", TOKEN) for url in variants]
    for dest in dests:
        assert dest.endpoint == f"{base}/internal/ingest/archive/v2"
        assert dest.id == expected_id
        assert TOKEN not in repr(dest)

    for bad in (
        f"{base}/internal/ingest/archive/v2/receipt",
        f"{base}/internal/ingest/archive/v3",
        f"{base}/other",
    ):
        with pytest.raises(ValueError, match="invalid_archive_endpoint"):
            Destination(bad, "alice", "financial", TOKEN)


def test_envelope_v2_defaults_legacy_and_sqlite_row():
    dest = Destination("https://archive.example.invalid", "alice", "financial", TOKEN)
    row = _row(account_ref="acct-1")
    env = delivery.envelope(dest, "chase", row)
    expected_v2_id = key(
        "archive-v2",
        "alice",
        "financial",
        "chase",
        row["sid"],
        row["record_id"],
        row["component_id"],
        row["digest"],
    )
    assert env == {
        "schema_version": "archive-v2",
        "delivery_id": expected_v2_id,
        "actor": "alice",
        "ledger_id": "financial",
        "sha256": row["digest"],
        "source_type": "paperpull",
        "provider_slug": "chase",
        "source_id": row["sid"],
        "record_id": row["record_id"],
        "component_id": row["component_id"],
        "account_ref": "acct-1",
        "bytes": len(DEMO_PDF),
        "restricted": False,
        "identity_strength": "weak",
        "evidence": "label",
        "legacy": None,
    }
    # Changing account_ref must not change v2 delivery_id.
    env_no_acct = delivery.envelope(dest, "chase", _row(account_ref=""))
    assert env_no_acct["delivery_id"] == expected_v2_id
    assert env_no_acct["evidence"] == "none"

    # Legacy JSON string expands to full strict v1 envelope using current bytes/digest/dest.
    legacy_ref = {
        "sid": "1" * 64,
        "record_id": "2" * 64,
        "component_id": "3" * 64,
        "account_ref": "old-acct",
    }
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """CREATE TABLE rows(
                sid TEXT, record_id TEXT, component_id TEXT, restricted INTEGER,
                account_ref TEXT, digest TEXT, size INTEGER,
                wire_version INTEGER, strong INTEGER, evidence TEXT, legacy TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO rows VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["sid"],
                row["record_id"],
                row["component_id"],
                1,
                "acct-1",
                row["digest"],
                row["size"],
                2,
                1,
                "verified",
                json.dumps(legacy_ref),
            ),
        )
        sql_row = conn.execute("SELECT * FROM rows").fetchone()
    finally:
        conn.close()

    env_with_legacy = delivery.envelope(dest, "chase", sql_row)
    assert env_with_legacy["identity_strength"] == "strong"
    assert env_with_legacy["evidence"] == "verified"
    assert env_with_legacy["restricted"] is True
    assert env_with_legacy["legacy"] == {
        "schema_version": "archive-v1",
        "delivery_id": key(
            "archive-v1",
            "alice",
            "financial",
            "chase",
            legacy_ref["sid"],
            legacy_ref["record_id"],
            legacy_ref["component_id"],
            legacy_ref["account_ref"],
            row["digest"],
        ),
        "actor": "alice",
        "ledger_id": "financial",
        "sha256": row["digest"],
        "source_type": "paperpull",
        "provider_slug": "chase",
        "source_id": legacy_ref["sid"],
        "record_id": legacy_ref["record_id"],
        "component_id": legacy_ref["component_id"],
        "account_ref": legacy_ref["account_ref"],
        "bytes": len(DEMO_PDF),
        "restricted": True,
    }


def test_lost_ack_after_route_change_recovers_via_receipt_without_reupload():
    stored: set[str] = set()
    fail_first_upload = True

    def handle(req: dict[str, Any], _n: int):
        nonlocal fail_first_upload
        assert req["authorization"] == f"Bearer {TOKEN}"
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            env = req["json"]
            assert env["schema_version"] == "archive-v2"
            disp = "already_accepted" if env["delivery_id"] in stored else "absent"
            return 200, json.dumps(_ack(env, disp)).encode(), {}
        if req["path"] == "/internal/ingest/archive/v2":
            env = req["envelope"]
            assert req["file_bytes"] == DEMO_PDF
            assert req["filename"] == "document.pdf"
            stored.add(env["delivery_id"])
            if fail_first_upload:
                fail_first_upload = False
                return 502, b"bad gateway", {}
            return 200, json.dumps(_ack(env, "created")).encode(), {}
        return 404, b"not found", {}

    row = _row(strong=1, evidence="verified", account_ref="acct-1")
    with _loopback_server(handle) as (port, calls):
        dest_v1_url = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v1",
            "alice",
            "financial",
            TOKEN,
        )
        dest_v2_url = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v2",
            "alice",
            "financial",
            TOKEN,
        )
        assert dest_v1_url.id == dest_v2_url.id

        with pytest.raises(ValueError, match="delivery_failed"):
            send(dest_v1_url, "chase", row, DEMO_PDF)
        assert [c["path"] for c in calls] == [
            "/internal/ingest/archive/v2/receipt",
            "/internal/ingest/archive/v2",
        ]

        # Retry recovers via receipt lookup alone without uploading bytes again.
        assert send(dest_v2_url, "chase", row, DEMO_PDF) == "already_accepted"
        assert [c["path"] for c in calls] == [
            "/internal/ingest/archive/v2/receipt",
            "/internal/ingest/archive/v2",
            "/internal/ingest/archive/v2/receipt",
        ]


def test_receipt_suppressed_returns_without_upload():
    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            return 200, json.dumps(_ack(req["json"], "suppressed")).encode(), {}
        raise AssertionError(f"unexpected upload to {req['path']}")

    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        assert send(dest, "chase", _row(), DEMO_PDF) == "suppressed"
        assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"]


def test_old_v1_server_404_never_downgrades():
    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v1":
            raise AssertionError("must never downgrade to v1")
        return 404, b"not found", {}

    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v1",
            "alice",
            "financial",
            TOKEN,
        )
        with pytest.raises(ValueError, match="archive_endpoint_missing"):
            send(dest, "chase", _row(), DEMO_PDF)
        assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"]


def test_upload_endpoint_404_after_absent_receipt_never_downgrades():
    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            return 200, json.dumps(_ack(req["json"], "absent")).encode(), {}
        if req["path"] == "/internal/ingest/archive/v1":
            raise AssertionError("must never downgrade to v1")
        return 404, b"missing", {}

    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        with pytest.raises(ValueError, match="archive_endpoint_missing"):
            send(dest, "chase", _row(), DEMO_PDF)
        assert [c["path"] for c in calls] == [
            "/internal/ingest/archive/v2/receipt",
            "/internal/ingest/archive/v2",
        ]


def test_legacy_v1_pending_only_receipt_lookup_and_unresolved_when_absent():
    mode = "absent"

    def handle(req: dict[str, Any], _n: int):
        assert req["path"] == "/internal/ingest/archive/v2/receipt"
        env = req["json"]
        assert env["schema_version"] == "archive-v1"
        assert "identity_strength" not in env
        assert "legacy" not in env
        if mode == "conflict":
            return 409, b"ambiguous", {}
        return 200, json.dumps(_ack(env, mode)).encode(), {}

    row = _row(wire_version=1, account_ref="acct-old")
    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        with pytest.raises(ValueError, match="legacy_delivery_unresolved"):
            send(dest, "chase", row, DEMO_PDF)

        mode = "already_accepted"
        assert send(dest, "chase", row, DEMO_PDF) == "already_accepted"

        mode = "suppressed"
        assert send(dest, "chase", row, DEMO_PDF) == "suppressed"

        mode = "conflict"
        with pytest.raises(ValueError, match="delivery_conflict"):
            send(dest, "chase", row, DEMO_PDF)

        assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"] * 4


def test_receipt_409_conflict_holds_without_upload():
    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            return 409, b"ambiguous secret-body-canary", {}
        raise AssertionError("must not upload on 409 receipt conflict")

    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        with pytest.raises(ValueError) as exc_info:
            send(dest, "chase", _row(), DEMO_PDF)
        assert str(exc_info.value) == "delivery_conflict"
        assert "secret-body-canary" not in str(exc_info.value)
        assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"]


def test_malformed_acks_rejected_on_receipt_and_upload():
    receipt_override: dict[str, Any] | None = None
    receipt_raw: bytes | None = None
    upload_override: dict[str, Any] | None = None
    upload_raw: bytes | None = None

    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            if receipt_raw is not None:
                return 200, receipt_raw, {}
            ack = _ack(req["json"], "absent")
            if receipt_override:
                ack.update(receipt_override)
            return 200, json.dumps(ack).encode(), {}
        if req["path"] == "/internal/ingest/archive/v2":
            if upload_raw is not None:
                return 200, upload_raw, {}
            ack = _ack(req["envelope"], "linked")
            if upload_override:
                ack.update(upload_override)
            return 200, json.dumps(ack).encode(), {}
        return 404, b"", {}

    row = _row()
    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        # Receipt ack correlation & disposition rejections must not trigger upload.
        for bad_override in (
            {"schema_version": "archive-v1"},
            {"delivery_id": "wrong"},
            {"actor": "bob"},
            {"ledger_id": "other"},
            {"sha256": "0" * 64},
            {"disposition": []},
            {"disposition": "created"},
            {"disposition": "linked"},
            {"disposition": "private_review"},
            {"disposition": "wrong"},
        ):
            calls.clear()
            receipt_override = bad_override
            receipt_raw = None
            with pytest.raises(ValueError, match="invalid_acknowledgement"):
                send(dest, "chase", row, DEMO_PDF)
            assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"]

        for bad_raw in (b"not-json", b"[]", b" " * 4097):
            calls.clear()
            receipt_override = None
            receipt_raw = bad_raw
            with pytest.raises(ValueError, match="invalid_acknowledgement"):
                send(dest, "chase", row, DEMO_PDF)
            assert [c["path"] for c in calls] == ["/internal/ingest/archive/v2/receipt"]

        # Upload ack must reject 'absent', wrong schema_version, oversized, non-JSON.
        receipt_override = None
        receipt_raw = None
        for bad_override in (
            {"schema_version": "archive-v1"},
            {"disposition": "absent"},
            {"delivery_id": "wrong"},
        ):
            calls.clear()
            upload_override = bad_override
            upload_raw = None
            with pytest.raises(ValueError, match="invalid_acknowledgement"):
                send(dest, "chase", row, DEMO_PDF)
            assert [c["path"] for c in calls] == [
                "/internal/ingest/archive/v2/receipt",
                "/internal/ingest/archive/v2",
            ]

        calls.clear()
        upload_override = None
        upload_raw = b"{" + b" " * 4096 + b"}"
        with pytest.raises(ValueError, match="invalid_acknowledgement"):
            send(dest, "chase", row, DEMO_PDF)


def test_error_codes_redirect_refusal_and_local_guards_without_network():
    status_code = 401
    headers: dict[str, str] = {}

    def handle(req: dict[str, Any], _n: int):
        return status_code, b"private-error-detail", headers

    with _loopback_server(handle) as (port, calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest", "alice", "financial", TOKEN
        )
        # Local size and integrity guards fail before any HTTP request.
        with pytest.raises(ValueError, match="upload_size_limit"):
            send(dest, "chase", _row(size=MAX_UPLOAD_BYTES + 1), b"x" * (MAX_UPLOAD_BYTES + 1))
        with pytest.raises(ValueError, match="archive_integrity"):
            send(dest, "chase", _row(digest="0" * 64), DEMO_PDF)
        assert calls == []

        for code, expected in (
            (401, "unauthorized"),
            (403, "forbidden"),
            (413, "upload_size_limit"),
            (500, "delivery_failed"),
        ):
            status_code = code
            headers = {}
            with pytest.raises(ValueError) as exc_info:
                send(dest, "chase", _row(), DEMO_PDF)
            assert str(exc_info.value) == expected
            assert "private-error-detail" not in str(exc_info.value)

        # Redirects are refused and never followed with Bearer credentials.
        status_code = 302
        headers = {"Location": f"http://127.0.0.1:{port}/leaked"}
        before = len(calls)
        with pytest.raises(ValueError, match="delivery_failed"):
            send(dest, "chase", _row(), DEMO_PDF)
        assert len(calls) == before + 1

        # Connection drop on receipt lookup raises destination_unavailable without upload.
        status_code = None
        headers = {}
        before = len(calls)
        with pytest.raises(ValueError, match="destination_unavailable"):
            send(dest, "chase", _row(), DEMO_PDF)
        assert len(calls) == before + 1


def test_v2_upload_with_legacy_envelope_and_envelope_validation():
    dest = Destination("https://archive.example.invalid", "alice", "financial", TOKEN)
    for bad_row in (
        _row(wire_version=0),
        _row(wire_version=3),
        _row(wire_version=True),
        _row(wire_version="2"),
        _row(strong=2),
        _row(strong="yes"),
        _row(evidence="bogus"),
        _row(legacy="not-json"),
        _row(legacy=json.dumps({"sid": "1" * 64})),
        _row(
            legacy=json.dumps(
                {
                    "sid": "",
                    "record_id": "2" * 64,
                    "component_id": "3" * 64,
                    "account_ref": "",
                }
            )
        ),
        _row(
            legacy=json.dumps(
                {
                    "sid": "1" * 64,
                    "record_id": "2" * 64,
                    "component_id": "3" * 64,
                    "account_ref": "",
                    "extra": "nope",
                }
            )
        ),
        _row(
            wire_version=1,
            legacy=json.dumps(
                {
                    "sid": "1" * 64,
                    "record_id": "2" * 64,
                    "component_id": "3" * 64,
                    "account_ref": "",
                }
            ),
        ),
    ):
        with pytest.raises(ValueError):
            delivery.envelope(dest, "chase", bad_row)

    legacy_ref = {
        "sid": "1" * 64,
        "record_id": "2" * 64,
        "component_id": "3" * 64,
        "account_ref": "old-acct",
    }

    def handle(req: dict[str, Any], _n: int):
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            env = req["json"]
            assert env["legacy"]["schema_version"] == "archive-v1"
            assert env["legacy"]["source_id"] == legacy_ref["sid"]
            return 200, json.dumps(_ack(env, "absent")).encode(), {}
        if req["path"] == "/internal/ingest/archive/v2":
            env = req["envelope"]
            assert env["legacy"]["schema_version"] == "archive-v1"
            assert env["legacy"]["account_ref"] == "old-acct"
            assert req["file_bytes"] == DEMO_PDF
            return 200, json.dumps(_ack(env, "created")).encode(), {}
        return 404, b"", {}

    row = _row(
        strong=1,
        evidence="verified",
        account_ref="new-acct",
        legacy=json.dumps(legacy_ref),
    )
    with _loopback_server(handle) as (port, calls):
        live_dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v2",
            "alice",
            "financial",
            TOKEN,
        )
        assert send(live_dest, "chase", row, DEMO_PDF) == "created"
        assert [c["path"] for c in calls] == [
            "/internal/ingest/archive/v2/receipt",
            "/internal/ingest/archive/v2",
        ]


def test_reconcile_retains_pending_snapshot_and_reason_on_wire_errors(tmp_path):
    from statement_fetch.archives import reconciliation as rec
    from statement_fetch.archives.models import ArchiveSource, DocumentCandidate, Inventory

    upstream = tmp_path / "in"
    upstream.mkdir()
    pdf = upstream / "statement.pdf"
    pdf.write_bytes(DEMO_PDF)
    source = ArchiveSource("one", "chase", "default", upstream / "index.csv", (upstream,))
    item = DocumentCandidate("rec-1", "primary", pdf.name)
    root = tmp_path / "state"

    mode = "404"

    def handle(req: dict[str, Any], _n: int):
        if mode == "404":
            return 404, b"old server", {}
        if mode == "409":
            return 409, b"ambiguous", {}
        if req["path"] == "/internal/ingest/archive/v2/receipt":
            return 200, json.dumps(_ack(req["json"], "absent")).encode(), {}
        return 200, json.dumps(_ack(req["envelope"], "created")).encode(), {}

    with _loopback_server(handle) as (port, _calls):
        dest = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v1",
            "alice",
            "financial",
            TOKEN,
        )
        first = rec.reconcile(
            source, lambda _: Inventory(1, (item,)), root, destination=dest
        )
        assert first.reasons["archive_endpoint_missing"] == 1
        assert first.counts["pending_delivery"] == 1
        assert len(list(root.glob("*/*.pdf"))) == 1

        mode = "409"
        second = rec.reconcile(
            source, lambda _: Inventory(1, (item,)), root, destination=dest
        )
        assert second.reasons["delivery_conflict"] == 1
        assert second.counts["pending_delivery"] == 1
        assert len(list(root.glob("*/*.pdf"))) == 1

        mode = "ok"
        dest_v2 = Destination(
            f"http://127.0.0.1:{port}/internal/ingest/archive/v2",
            "alice",
            "financial",
            TOKEN,
        )
        attempts = len(_calls)
        held = rec.reconcile(source, lambda _: Inventory(1, (item,)), root, destination=dest_v2)
        assert held.counts["held"] == 1 and held.counts["pending_delivery"] == 1
        assert len(_calls) == attempts
        assert rec.inspect(root).counts["held"] == 1
        third = rec.reconcile(
            source, lambda _: Inventory(1, (item,)), root, destination=dest_v2, retry_held=True
        )
        assert third.counts["created"] == 1
        assert third.counts["pending_delivery"] == 0
        assert not list(root.glob("*/*.pdf"))
