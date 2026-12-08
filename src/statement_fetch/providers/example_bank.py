"""Public example provider template for `statement-fetch` (`example-bank`).

Demonstrates the complete Zero-LLM-in-Bank async `Provider` contract importing
exclusively from `statement_fetch.api`:
  - Declarative `ProviderSpec`, `ArtifactSpec` (with structural validators), and `OptionSpec`
  - Optional loopback `base_url` override so `example-bank` runs end-to-end against `statement_fetch.demo`
  - Human login detection (`is_logged_in`)
  - Deterministic download (`page.download(Click(...))`) + manifest-first staging (`Stage.add`)
  - Cooperative `--skip-existing` support when re-running against an existing `--output-dir`
  - Guaranteed session logoff (`logoff`)

Real institution providers live in separate packages registered via the
`statement_fetch.providers` entry-point group.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from ..api import (
    AccountsRequest,
    ArtifactSpec,
    Click,
    FetchRequest,
    OptionSpec,
    Page,
    ProviderSpec,
    Stage,
    WebTarget,
    validate_csv,
    validate_pdf,
)


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _host_of(url: str, *, loopback_only: bool = False) -> str:
    if not url or "\\" in url or any(ord(c) < 32 for c in url):
        raise ValueError(f"Invalid base_url: {url!r}")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError(f"Invalid base_url: {url!r}")
    if loopback_only and host not in _LOOPBACK_HOSTS:
        raise ValueError(f"base_url override must target loopback (127.0.0.1/localhost/::1), got {url!r}")
    if parts.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Insecure non-loopback base_url: {url!r}")
    if parts.scheme not in ("https", "http"):
        raise ValueError(f"Unsupported base_url scheme: {url!r}")
    return host


class ExampleBankProvider:
    """Reference async provider template targeting a synthetic local or demo portal."""

    def __init__(self, *, base_url: str = "https://demo.example-bank.invalid") -> None:
        self.base_url = base_url.rstrip("/")
        self.spec = ProviderSpec(
            id="example-bank",
            display_name="Example Bank (Template)",
            target=WebTarget(
                login_url=f"{self.base_url}/login",
                allowed_hosts=(_host_of(self.base_url),),
            ),
            artifacts=(
                ArtifactSpec(
                    id="csv",
                    default=True,
                    description="Monthly transactions CSV",
                    validator=validate_csv,
                    category="data_export",
                    format="csv",
                ),
                ArtifactSpec(
                    id="pdf",
                    default=True,
                    description="Monthly statement PDF",
                    validator=validate_pdf,
                    category="statement",
                    format="pdf",
                ),
            ),
            options=(
                OptionSpec(name="account", type="str", default="checking", choices=("checking", "savings"), help="Account slug"),
                OptionSpec(name="base_url", type="str", default="", help="Override portal base URL (e.g. local demo server)"),
            ),
            supports_accounts=False,
        )

    def resolve_target(self, req: FetchRequest | AccountsRequest) -> WebTarget:
        raw = str(req.options.get("base_url") or "").strip().rstrip("/")
        if raw:
            return WebTarget(login_url=f"{raw}/login", allowed_hosts=(_host_of(raw, loopback_only=True),))
        assert isinstance(self.spec.target, WebTarget)
        return self.spec.target

    async def is_logged_in(self, page: Page) -> bool:
        cur = await page.url()
        if "/login" in cur:
            return False
        return (await page.locator('[data-testid="dashboard-ready"]').count()) > 0

    async def fetch(self, page: Page, req: FetchRequest, stage: Stage) -> None:
        selected = req.artifacts or self.spec.default_artifact_ids()
        account = str(req.options.get("account") or "checking").strip().lower()
        period = f"{req.period_start.isoformat()}_to_{req.period_end.isoformat()}"

        if "csv" in selected:
            csv_name = f"example-bank--{account}-transactions_{period}.csv"
            reused_csv = (
                stage.reuse_existing(
                    csv_name,
                    artifact_id="csv",
                    kind=f"{account}-transactions",
                    period=period,
                    currency="USD",
                    scope="one",
                    meta={"account": account},
                )
                if req.skip_existing
                else None
            )
            if reused_csv is None:
                dl_csv = await page.download(
                    Click(f'[data-testid="download-csv-{account}"]'),
                    suffixes=(".csv",),
                    timeout_s=20.0,
                )
                stage.add(
                    dl_csv,
                    artifact_id="csv",
                    kind=f"{account}-transactions",
                    period=period,
                    filename=csv_name,
                    currency="USD",
                    scope="one",
                    meta={"account": account},
                )

        if "pdf" in selected:
            pdf_name = f"example-bank--{account}-statement_{req.period_end:%Y-%m}.pdf"
            reused_pdf = (
                stage.reuse_existing(
                    pdf_name,
                    artifact_id="pdf",
                    kind=f"{account}-statement",
                    period=f"{req.period_end:%Y-%m}",
                    scope="one",
                    meta={"account": account},
                )
                if req.skip_existing
                else None
            )
            if reused_pdf is None:
                dl_pdf = await page.download(
                    Click(f'[data-testid="download-pdf-{account}"]'),
                    suffixes=(".pdf",),
                    timeout_s=20.0,
                )
                stage.add(
                    dl_pdf,
                    artifact_id="pdf",
                    kind=f"{account}-statement",
                    period=f"{req.period_end:%Y-%m}",
                    filename=pdf_name,
                    scope="one",
                    meta={"account": account},
                )

    async def logoff(self, page: Page) -> None:
        btn = page.locator('[data-testid="logout-button"]').first()
        if await btn.count() > 0:
            await btn.click(timeout_ms=5_000)
            await page.sleep(0.1)
