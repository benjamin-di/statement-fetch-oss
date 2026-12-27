import hashlib
import json
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from statement_fetch.archives.delivery import Destination, send
from statement_fetch.demo import DEMO_PDF


def test_archive_route_and_strict_acknowledgement():
    result = {}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(self.path)
            if self.path == "/internal/ingest/archive/v2/receipt":
                envelope = json.loads(body)
                assert "artifacts" not in envelope and "coverage" not in envelope
                assert envelope["schema_version"] == "archive-v2"
                assert envelope["identity_strength"] == "weak"
                assert envelope["evidence"] == "none"
                assert envelope["legacy"] is None
                response = {
                    k: envelope[k]
                    for k in (
                        "schema_version",
                        "delivery_id",
                        "actor",
                        "ledger_id",
                        "sha256",
                    )
                }
                response.update(disposition="absent")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
                return
            msg = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\n\n".encode() + body
            )
            field, file = msg.iter_parts()
            assert file.get_payload(decode=True) == DEMO_PDF
            envelope = json.loads(field.get_payload(decode=True))
            assert "artifacts" not in envelope and "coverage" not in envelope
            assert envelope["schema_version"] == "archive-v2"
            assert envelope["identity_strength"] == "weak"
            assert envelope["evidence"] == "none"
            assert envelope["legacy"] is None
            response = {
                k: envelope[k]
                for k in (
                    "schema_version",
                    "delivery_id",
                    "actor",
                    "ledger_id",
                    "sha256",
                )
            }
            response.update(disposition="linked")
            response.update(result)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    row = dict(
        sid="a" * 64,
        record_id="b" * 64,
        component_id="c" * 64,
        restricted=0,
        account_ref="",
        digest=hashlib.sha256(DEMO_PDF).hexdigest(),
        size=len(DEMO_PDF),
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            dest = Destination(
                f"http://127.0.0.1:{server.server_port}/internal/ingest",
                "alice",
                "financial",
                "x" * 40,
            )
            assert send(dest, "chase", row, DEMO_PDF) == "linked"
            for field in (
                "schema_version",
                "actor",
                "ledger_id",
                "delivery_id",
                "sha256",
                "disposition",
            ):
                result.clear()
                result[field] = "wrong"
                with pytest.raises(ValueError, match="acknowledgement"):
                    send(dest, "chase", row, DEMO_PDF)
            assert calls == [
                "/internal/ingest/archive/v2/receipt",
                "/internal/ingest/archive/v2",
            ] * 7
        finally:
            server.shutdown()
            thread.join()


def test_delivery_config_rejects_unsafe_or_ambiguous_paths():
    for url in [
        "http://example.invalid",
        "https://example.invalid/a?token=bad",
        "https://example.invalid/other",
    ]:
        with pytest.raises(ValueError):
            Destination(url, "alice", "financial", "x" * 40)


def test_legacy_manifest_cannot_deliver_archive_descriptors(tmp_path):
    from statement_fetch._staging import load_manifest

    path = tmp_path / "manifest.json"
    for content in (
        {"schema_version": "archive-v1", "artifacts": []},
        {"format": "archive-receipts-v1", "versions": []},
    ):
        path.write_text(json.dumps(content))
        with pytest.raises(ValueError, match="Unsupported"):
            load_manifest(path)
