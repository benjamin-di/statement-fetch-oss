"""Tests for the public AccountsLibrarySink push delivery path."""
from __future__ import annotations

import json
import threading
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from statement_fetch import api
from statement_fetch.sinks.accounts_library import AccountsLibrarySink


def _stage_sample_manifest(tmp_path: Path) -> Path:
    stage = api.Stage("example-bank", stage_dir=tmp_path / "stage")
    stage.add_bytes(
        b"Date,Description,Amount\n2026-11-30,Coffee,-5.00\n",
        artifact_id="csv",
        kind="transactions",
        period="2026-11-01_to_2026-11-30",
        filename="example-bank-100001-usd-current_2026-11-01_to_2026-11-30.csv",
        meta={"rel": "100001"},
        validator=api.validate_csv,
    )
    return stage.write_manifest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))


def test_accounts_library_sink_config_validation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("STATEMENT_FETCH_AL_URL", raising=False)
    monkeypatch.delenv("STATEMENT_FETCH_AL_TOKEN", raising=False)
    sink = AccountsLibrarySink()
    with pytest.raises(ValueError, match="endpoint"):
        sink.validate_config({"token": "a" * 32})
    with pytest.raises(ValueError, match="token"):
        sink.validate_config({"endpoint": "http://127.0.0.1:8080/api/ingest", "token": "short"})
    with pytest.raises(ValueError, match="32"):
        sink.validate_config({"endpoint": "http://127.0.0.1:8080/api/ingest", "token": "a" * 20})
    with pytest.raises(ValueError, match="https://"):
        sink.validate_config({"endpoint": "http://evil.example/api/ingest", "token": "a" * 32})
    with pytest.raises(ValueError, match="Invalid"):
        sink.validate_config({"endpoint": "https://sink.example.invalid/api/ingest?x=1", "token": "a" * 32})
    sink.validate_config({"endpoint": "http://127.0.0.1:8080/api/ingest", "token": "a" * 32})


def test_encode_multipart_sanitizes_header_injection():
    from statement_fetch.sinks.accounts_library import _encode_multipart

    body, ctype = _encode_multipart(
        Path('evil\\"\r\nX-Injected: 1.csv'),
        b"a,b\n1,2\n",
        fields={'bad\\"\r\nkey': "val"},
    )
    assert ctype.startswith("multipart/form-data; boundary=")
    text = body.decode("utf-8")
    assert 'name="bad__key"' in text
    assert 'filename="evil__X-Injected: 1.csv"' in text
    assert "\r\nX-Injected:" not in text


def test_accounts_library_sink_deliver_dry_run_sha_tamper_and_redirect_refusal(tmp_path: Path):
    received: list[dict[str, object]] = []
    token = "test-al-ingest-bearer-token-32chars"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            if self.path == "/redirect":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "http://127.0.0.1/elsewhere")
                self.end_headers()
                return
            if self.headers.get("Authorization") != f"Bearer {token}":
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)
            received.append({
                "path": self.path,
                "actor": self.headers.get("X-AL-Actor"),
                "content_type": self.headers.get("Content-Type"),
                "body": raw_body,
            })
            self.send_response(HTTPStatus.CREATED)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"created","document":{"document_id":"doc_1"}}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        manifest_path = _stage_sample_manifest(tmp_path)
        sink = AccountsLibrarySink()
        cfg = {
            "endpoint": f"http://127.0.0.1:{port}/api/ingest",
            "token": token,
            "actor": "alice",
        }

        # 1. Dry-run verifies SHA-256 without hitting network
        dr = sink.deliver(manifest_path, config=cfg, dry_run=True)
        assert dr.ok is True and dr.status == "dry_run" and len(dr.delivered) == 1
        assert received == []

        # 2. Live push delivers multipart payload with bearer + X-AL-Actor, then POSTs /complete
        res = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert res.ok is True and res.status == "uploaded" and len(res.delivered) == 1
        assert len(received) == 2
        assert received[0]["path"] == "/api/ingest"
        assert received[0]["actor"] == "alice"
        assert b'name="provenance"' in received[0]["body"]  # type: ignore[operator]
        assert b'name="channel"\r\n\r\npush' in received[0]["body"]  # type: ignore[operator]
        assert received[1]["path"] == "/api/ingest/complete"
        assert received[1]["actor"] == "alice"
        complete_default = json.loads(received[1]["body"].decode("utf-8"))  # type: ignore[union-attr]
        assert complete_default["channel"] == "push"
        assert "account_id" not in complete_default
        assert "ledger_id" not in complete_default

        # 2b. Complete payload AND per-file multipart upload include run_id, account_id, ledger_id, and channel
        received.clear()
        res_scoped = sink.deliver(
            manifest_path,
            config={
                **cfg,
                "channel": "cli_sync",
                "account_id": "acct_example_1",
                "ledger_id": "financial",
                "run_id": "run_2026_12_05_abc",
            },
            dry_run=False,
        )
        assert res_scoped.ok is True
        ingest_body = received[0]["body"].decode("utf-8", errors="replace")  # type: ignore[union-attr]
        assert 'name="run_id"\r\n\r\nrun_2026_12_05_abc' in ingest_body
        assert '"run_id": "run_2026_12_05_abc"' in ingest_body
        complete_scoped = json.loads(received[1]["body"].decode("utf-8"))  # type: ignore[union-attr]
        assert complete_scoped["channel"] == "cli_sync"
        assert complete_scoped["account_id"] == "acct_example_1"
        assert complete_scoped["ledger_id"] == "financial"
        assert complete_scoped["run_id"] == "run_2026_12_05_abc"

        # 3. Redirect is refused fail-closed
        r_redir = sink.deliver(
            manifest_path,
            config={**cfg, "endpoint": f"http://127.0.0.1:{port}/redirect"},
            dry_run=False,
        )
        assert r_redir.ok is False and len(r_redir.failed) == 1
        assert "Refused redirect" in r_redir.failed[0]["error"]
        failure = json.loads(received[-1]["body"])
        assert failure["delivery_failed"] and failure["failed_artifacts"] == ["csv"]
        assert "csv" not in failure["coverage"]

        # 4. SHA-256 tamper is rejected before network call
        target_csv = next((tmp_path / "stage").glob("*.csv"))
        target_csv.write_bytes(b"tampered,data\n1,2\n")
        r_tamper = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert r_tamper.ok is False and "sha256 mismatch" in r_tamper.failed[0]["error"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_accounts_library_sink_complete_failure_and_status_downgrade(tmp_path: Path):
    received_complete: list[dict[str, object]] = []
    token = "test-al-complete-failure-token-32c"
    mode = {"fail_complete": True, "fail_ingest": False}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)
            if self.path.endswith("/complete"):
                received_complete.append(json.loads(raw_body.decode("utf-8")))
                if mode["fail_complete"]:
                    self.send_response(HTTPStatus.INTERNAL_SERVER_ERROR)
                    self.end_headers()
                    self.wfile.write(b'{"error":"db down"}')
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            if mode["fail_ingest"]:
                self.send_response(HTTPStatus.BAD_GATEWAY)
                self.end_headers()
                self.wfile.write(b'{"error":"ingest failed"}')
                return
            self.send_response(HTTPStatus.CREATED)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"created","document":{"document_id":"doc_1"}}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        manifest_path = _stage_sample_manifest(tmp_path)
        sink = AccountsLibrarySink()
        assert sink.deliver_on_empty is True
        cfg = {"endpoint": f"http://127.0.0.1:{port}/api/ingest", "token": token, "actor": "alice"}

        # 1. /complete 500 failure sets ok=False, appends _complete to failed, downgrades status
        res = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert res.ok is False
        assert res.status == "partial"
        assert any(f["name"] == "_complete" for f in res.failed)

        # 2. Ingest failure downgrades manifest_status sent to /complete from "ok" -> "error"
        received_complete.clear()
        mode["fail_complete"] = False
        mode["fail_ingest"] = True
        res2 = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert res2.ok is False
        assert res2.status == "failed"
        assert len(received_complete) == 1
        assert received_complete[0]["status"] == "error"
        assert received_complete[0]["errors"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_upload_stage_dir_accounts_library_never_uploads_manifest(tmp_path: Path, capsys):
    from statement_fetch import cli

    received_bodies: list[bytes] = []
    token = "test-cli-upload-al-token-32chars!"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)
            received_bodies.append(raw_body)
            self.send_response(HTTPStatus.CREATED)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"created","document":{"document_id":"doc_cli_1"}}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        manifest_path = _stage_sample_manifest(tmp_path)
        stage_dir = manifest_path.parent
        rc = cli.main([
            "upload",
            str(stage_dir),
            "--sink",
            "accounts-library",
            "--sink-opt",
            f"endpoint=http://127.0.0.1:{port}/api/ingest",
            "--sink-opt",
            f"token={token}",
            "--sink-opt",
            "actor=alice",
            "--json",
        ])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["sink"] == "accounts-library"
        assert len(received_bodies) == 2  # 1 statement + 1 /complete (never manifest.json)
        assert b'filename="manifest.json"' not in received_bodies[0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_accounts_library_sink_fail_closed_before_network_on_tampered_sha_and_partial_downgrade(tmp_path: Path):
    received_paths: list[str] = []
    received_complete: list[dict] = []
    token = "test-fail-closed-al-token-32chars!!"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            received_paths.append(self.path)
            if self.path.endswith("/complete"):
                received_complete.append(json.loads(body.decode("utf-8")))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(HTTPStatus.BAD_GATEWAY)
            self.end_headers()
            self.wfile.write(b'{"error":"ingest failed"}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        manifest_path = _stage_sample_manifest(tmp_path / "tamper")
        # Tamper staged file so sha256 fails verification
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        art_file = manifest_path.parent / data["artifacts"][0]["path"]
        art_file.write_bytes(b"%PDF-1.4 tampered\n%%EOF\n")

        sink = AccountsLibrarySink()
        cfg = {"endpoint": f"http://127.0.0.1:{port}/api/ingest", "token": token, "actor": "alice"}
        res = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert res.ok is False
        assert res.status == "verification_error"
        assert received_paths == [], f"Expected zero network calls on manifest verification failure, got {received_paths}"

        # Partial manifest with total upload failure downgrades /complete status to "error"
        manifest_path2 = _stage_sample_manifest(tmp_path / "partial")
        m2 = json.loads(manifest_path2.read_text(encoding="utf-8"))
        m2["status"] = "partial"
        manifest_path2.write_text(json.dumps(m2), encoding="utf-8")
        res2 = sink.deliver(manifest_path2, config=cfg, dry_run=False)
        assert res2.ok is False
        assert len(received_complete) == 1
        assert received_complete[0]["status"] == "error"
    finally:
        srv.shutdown()
        srv.server_close()


def test_accounts_library_sink_forwards_observed_inventory_on_complete(tmp_path: Path):
    received_complete: list[dict] = []
    token = "test-observed-forward-token-32ch!!"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            if self.path.endswith("/complete"):
                received_complete.append(json.loads(body.decode("utf-8")))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(HTTPStatus.CREATED)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"created","document":{"document_id":"doc_1"}}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        stage = api.Stage("example-bank", stage_dir=tmp_path / "stage_obs")
        stage.observe_account(ref="100001", kind="checking", currency="USD")
        stage.observe_item("statement", key="stmt-2026-11", period="2026-11", account_ref="100001")
        stage.observe_unrecognized("unknown_notice", count=2)
        stage.record_confirmation("statement", "otp_required", "timed_out", waited_s=12.5)
        manifest_path = stage.write_manifest(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))

        sink = AccountsLibrarySink()
        cfg = {"endpoint": f"http://127.0.0.1:{port}/api/ingest", "token": token, "actor": "alice"}
        res = sink.deliver(manifest_path, config=cfg, dry_run=False)
        assert res.ok is True
        assert len(received_complete) == 1
        obs = received_complete[0].get("observed")
        assert isinstance(obs, dict)
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert obs == manifest_data["observed"]
        assert obs["complete"] is True
        assert obs["accounts"] == [{"ref": "100001", "kind": "current", "currency": "USD"}]
        assert "statement" in obs["artifacts"]
        assert obs["artifacts"]["statement"]["complete"] is True
        assert len(obs["artifacts"]["statement"]["items"]) == 1
        assert sum(obs["unrecognized"].values()) == 2
        assert obs["confirmations"] == [{
            "artifact": "statement",
            "reason": "otp_required",
            "outcome": "timed_out",
            "waited_s": 12.5,
        }]
    finally:
        srv.shutdown()
        srv.server_close()


def test_manifest_snapshot_cannot_supply_missing_provider_evidence(tmp_path):
    stage = api.Stage("example-bank", stage_dir=tmp_path / "stage")
    start, end = date(2026, 11, 1), date(2026, 11, 30)
    report = stage.to_manifest_payload(requested_artifacts=("pdf",), period_start=start, period_end=end)
    assert stage.coverage == {}
    assert report["status"] == "error"
    assert stage.finalize(("pdf",), start, end) == "error"
    assert report["coverage"] == stage.coverage


def test_coverage_snapshot_preserves_distinct_account_evidence(tmp_path):
    snapshots = []
    for i, refs in enumerate([("alpha", "beta"), ("beta", "alpha")]):
        stage = api.Stage("example-bank", stage_dir=tmp_path / str(i))
        for ref in refs:
            stage.record_coverage("pdf", account_ref=ref, exhausted=ref == "beta",
                                  covered_from="2026-01-01", covered_to="2026-02-28",
                                  truncated_reason="session_budget" if ref == "alpha" else "")
        assert stage.finalize(("pdf",), date(2026, 1, 1), date(2026, 2, 28)) == "partial"
        entry = stage.to_manifest_payload()["coverage"]["pdf"]
        assert not entry["exhausted"] and not entry["covered_from"]
        assert [(x["account_ref"], x["exhausted"]) for x in entry["by_account"]] == [
            ("alpha", False), ("beta", True)]
        snapshots.append(entry)
        entry["by_account"][0]["exhausted"] = True
        assert not stage.coverage["pdf"]["by_account"][0]["exhausted"]
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("scoped_failure", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_mixed_scope_keeps_failure(tmp_path, scoped_failure, reverse):
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    calls = [
        dict(account_ref="alpha" if scoped_failure else None, exhausted=False, truncated_reason="short_scan"),
        dict(account_ref=None if scoped_failure else "alpha", exhausted=True),
    ]
    for claim in reversed(calls) if reverse else calls:
        stage.record_coverage("pdf", **claim)
    entry = stage.coverage["pdf"]
    assert not entry["exhausted"] and entry["truncated_reason"] == "short_scan"


@pytest.mark.parametrize("reason", ["provider_error", "session_budget"])
def test_uniform_accounts_and_poisoning(tmp_path, reason):
    stage = api.Stage("example-bank", stage_dir=tmp_path)
    for ref in ("alpha", "beta"):
        stage.record_coverage("pdf", account_ref=ref, covered_from="2026-01-01", covered_to="2026-01-31")
    assert stage.finalize(("pdf",), None, None) == "empty"
    assert stage.coverage["pdf"]["account_refs"] == ["alpha", "beta"]
    stage.record_coverage("pdf", account_ref="beta", exhausted=False)
    assert "by_account" in stage.coverage["pdf"]
    if reason == "provider_error":
        stage.error("failed")
    else:
        stage.skip("pdf", reason, exhausted=False)
    stage.finalize(("pdf",), None, None)
    entry = stage.coverage["pdf"]
    assert "by_account" not in entry and entry["truncated_reason"] == reason
