"""Zero-dependency loopback demo bank portal for testing and demonstrating `example-bank`."""
from __future__ import annotations

import contextlib
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEMO_CSV = b"Date,Description,Amount,Currency,Balance\n2026-11-30,PAYROLL,1000.00,USD,2500.00\n"


def _sample_statement() -> bytes:
    """Build one synthetic page using standard PDF fonts, with no runtime dependencies."""
    content = b"""0.06 0.15 0.23 rg 0 644 612 148 re f
1 1 1 rg
BT /Bold 25 Tf 44 731 Td (Example Bank) Tj ET
BT /Regular 14 Tf 44 694 Td (Monthly statement   /   November 2026) Tj ET
0.06 0.15 0.23 rg
BT /Bold 12 Tf 44 582 Td (Opening balance) Tj 192 0 Td (Deposits) Tj 165 0 Td (Closing balance) Tj ET
BT /Regular 17 Tf 44 550 Td (USD 1,500.00) Tj 192 0 Td (USD 1,000.00) Tj ET
0.02 0.42 0.36 rg
BT /Bold 17 Tf 401 550 Td (USD 2,500.00) Tj ET
0.92 0.96 0.96 rg 44 454 524 36 re f
0.06 0.15 0.23 rg
BT /Bold 11 Tf 56 468 Td (Date) Tj 110 0 Td (Description) Tj 158 0 Td (Amount) Tj 122 0 Td (Balance) Tj ET
BT /Regular 12 Tf 56 428 Td (30 Nov 2026) Tj 110 0 Td (PAYROLL) Tj 158 0 Td (+1,000.00) Tj 122 0 Td (2,500.00) Tj ET
0.28 0.36 0.43 rg
BT /Regular 11 Tf 44 46 Td (Sample data for the statement-fetch demo) Tj ET
"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /Regular 5 0 R /Bold 6 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
    ]
    # PDF cross-references point to byte offsets, including the header and newlines.
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    start = len(pdf)
    size = len(objects) + 1
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n" % (size, start))
    return bytes(pdf) + b"%%EOF\n"


DEMO_PDF = _sample_statement()

_LOGIN_HTML = """<!doctype html>
<html><head><title>Example Bank Login</title></head>
<body>
  <h1>Example Bank (Demo Portal)</h1>
  <p>Click below to sign in (no credentials required in demo mode).</p>
  <form method="GET" action="/dashboard">
    <button type="submit" data-testid="login-button">Sign in</button>
  </form>
</body></html>
"""

_DASHBOARD_HTML = """<!doctype html>
<html><head><title>Example Bank Dashboard</title></head>
<body>
  <div data-testid="dashboard-ready">Signed in to Example Bank</div>
  <a href="/download/checking.csv" download="checking-txns.csv" data-testid="download-csv-checking">Download Checking CSV</a>
  <a href="/download/checking.pdf" download="checking-stmt.pdf" data-testid="download-pdf-checking">Download Checking PDF</a>
  <a href="/download/savings.csv" download="savings-txns.csv" data-testid="download-csv-savings">Download Savings CSV</a>
  <a href="/download/savings.pdf" download="savings-stmt.pdf" data-testid="download-pdf-savings">Download Savings PDF</a>
  <form method="GET" action="/logout">
    <button type="submit" data-testid="logout-button">Log out</button>
  </form>
</body></html>
"""

_LOGOUT_HTML = """<!doctype html>
<html><head><title>Signed Out</title></head>
<body><div data-testid="logged-out">Signed out.</div></body></html>
"""


class _DemoHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send(self, body: bytes, content_type: str, *, filename: str = "") -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/login"):
            self._send(_LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/dashboard":
            self._send(_DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/logout":
            self._send(_LOGOUT_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path.startswith("/download/") and path.endswith(".csv"):
            self._send(DEMO_CSV, "text/csv; charset=utf-8", filename=path.rsplit("/", 1)[-1])
        elif path.startswith("/download/") and path.endswith(".pdf"):
            self._send(DEMO_PDF, "application/pdf", filename=path.rsplit("/", 1)[-1])
        else:
            self.send_error(HTTPStatus.NOT_FOUND)


@contextlib.contextmanager
def run_demo_server(host: str = "127.0.0.1", port: int = 0):
    """Context manager running the loopback Example Bank demo portal on `http://127.0.0.1:<port>`."""
    srv = ThreadingHTTPServer((host, port), _DemoHandler)
    actual_port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{actual_port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def main(argv: list[str] | None = None) -> int:
    """Run the loopback Example Bank demo portal until interrupted."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m statement_fetch.demo",
        description="Run the local loopback Example Bank demo portal for testing.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="TCP port (default: 8765; 0 for ephemeral).")
    args = parser.parse_args(argv)
    srv = ThreadingHTTPServer((args.host, args.port), _DemoHandler)
    actual_port = srv.server_address[1]
    print(f"Example Bank demo portal listening on http://{args.host}:{actual_port} (Ctrl-C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
