"""Zero-dependency loopback demo bank portal for testing and demonstrating `example-bank`."""
from __future__ import annotations

import contextlib
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEMO_CSV = b"Date,Description,Amount,Currency,Balance\n2026-11-30,PAYROLL,1000.00,USD,2500.00\n"
DEMO_PDF = b"%PDF-1.4\n% synthetic example-bank statement\n%%EOF\n"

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
