# statement-fetch

Zero-LLM async fetcher, structural validator, and pluggable sink runner for statements, invoices, and documents from authenticated portals and apps.

## What It's For

Any authenticated web portal or app behind human login/2FA that periodically issues PDFs, CSVs, JSONs, or ZIP archives can be automated as a small deterministic provider plugin — without ever handing credentials or live sessions to an LLM:

- **Banking, cards & brokerage:** monthly statements, transaction CSVs, trade confirmations, custody and tax reports.
- **Private funds & wealth portals:** quarterly partner reports, capital calls, distributions, K-1s, and audit letters.
- **Insurance & healthcare:** policy documents, claims summaries, explanation-of-benefits (EOBs), and annual tax certificates from insurer postboxes.
- **Billing, utilities & SaaS/cloud:** monthly VAT invoices and usage exports from telecoms, utilities, cloud providers, and SaaS billing portals.
- **Payroll, HR & pensions:** payslips, annual wage/tax statements, and retirement or pension summaries.
- **Government, tax & property:** tax assessment notices, social-security records, and mortgage/HOA/property-management statements.
- **Downstream pipelines (via `statement_fetch.sinks`):** route verified, SHA-256-hashed manifests directly into personal accounting ledgers, document management systems (e.g. Paperless-ngx), encrypted local folders, or private knowledge bases.

## Security Model ("Zero-LLM-in-Portal")

1. **Human sign-in:** A real session host (built-in Chromium/Chrome for web, or a third-party mobile/custom host plugin) opens the target. The human completes authentication and 2FA; no credentials or LLM tokens touch the live session.
2. **Per-host confinement:** Each host enforces and documents its own confinement boundary. Built-in `playwright` and `chrome` hosts confine top-level navigations, HTTP 3xx redirects (single/multi-hop and POST), `target="_blank"` popups, and in-page `fetch_bytes()` calls to the provider's declared `WebTarget.allowed_hosts` via Chromium CDP `Fetch.enable` and context routing (`chrome-attach` enforces tab-scoped CDP confinement). Custom/mobile host plugins define and enforce their own target confinement.
3. **Deterministic fetch & atomic staging:** After `is_logged_in()` succeeds, deterministic provider code downloads documents into a per-run `0o700` staging directory, validates every artifact using its declared validator (defaulting to non-empty; built-in validators cover PDF, CSV, JSON, and bounded ZIP), writes `0o600` artifacts with SHA-256 digests, and produces a portable `manifest.json`.
4. **Guaranteed logoff & pluggable sinks:** `logoff()` and host teardown run in `finally:` even on error or Ctrl-C. Sinks (`statement_fetch.sinks`) verify every manifest entry and SHA-256 before delivering.

## Installation

Requires Python 3.11+:

```bash
pip install "statement-fetch[playwright]"
playwright install chromium
```

## Quickstart (Demo Portal, From a Clone)

Install Chromium into the project environment:

```bash
uv run --extra playwright playwright install chromium
```

In one terminal, start the bundled zero-dependency loopback demo portal:

```bash
uv run python -m statement_fetch.demo --port 8765
```

In another terminal, fetch statements and export them to a local directory with an immutable receipt manifest:

```bash
uv run --extra playwright statement-fetch fetch example-bank \
  --opt base_url=http://127.0.0.1:8765 \
  --upload --sink dir --sink-dir ./exported
```

Verify a staged or exported manifest offline:

```bash
uv run statement-fetch upload ./exported/manifest-*.json --local-only --json
```

## Built-in Providers

In addition to `example-bank`, `statement-fetch` includes deterministic providers for:

- **`ibkr`** — Interactive Brokers Client Portal (annual tax ZIPs, monthly/annual activity PDFs; regional entity portal selectable via `--opt region=...`)
- **`paypal`** — PayPal personal accounts (monthly statement PDFs & activity CSVs; account timezone selectable via `--opt timezone=...`)
- **`deutsche-bank`** — Deutsche Bank Germany (`meine.deutsche-bank.de` account/card turnovers & Postfach PDFs)
- **`revolut`** — Revolut Personal on Android (`--host agent-device` + `android/statement-sink` share receiver)

See [docs/providers.md](docs/providers.md) for artifacts, options, and setup details.

## Session Hosts (`--host`)

`statement-fetch` supports three built-in browser hosts (via the optional `[playwright]` extra, with zero browser extensions or background daemons) plus an Android host (`agent-device` via `adb`):

| Host | Command | Best for | Confinement |
|---|---|---|---|
| `playwright` *(default for web)* | `--host playwright` | Isolated ephemeral Playwright Chromium | Full browser-context + CDP `Fetch.enable` + popup confinement |
| `chrome` | `--host chrome` *(optional `--host-opt profile=<dir>`)* | Installed Google Chrome with a dedicated `0o700` persistent profile (keeps password-manager extensions & trusted-device cookies; no `playwright install chromium` needed) | Full browser-context + CDP `Fetch.enable` + popup confinement |
| `chrome-attach` | `--host chrome-attach` *(optional `--host-opt cdp_url=...`)* | Attaching to your already-open Chrome via `chrome://inspect/#remote-debugging` (auto-discovers `DevToolsActivePort`, never closes Chrome or other tabs) | Tab-scoped CDP `Fetch.enable` (main tab + 3xx redirects + `fetch_bytes`; shares your live Chrome context) |
| `agent-device` *(default for Android)* | `--host agent-device` *(optional `--host-opt serial=...`)* | Android mobile apps over `adb` + `agent-device` (e.g. `revolut`) | Package-allowlist foreground gating + flock device exclusion |

```bash
# Check host readiness (does not require bundled Chromium for chrome / chrome-attach)
statement-fetch doctor --host chrome
statement-fetch doctor --host chrome-attach

# Optional one-time setup for --host chrome (install password-manager extensions into the dedicated profile, then close Chrome)
statement-fetch host-setup chrome

# Run with installed Chrome (persistent dedicated profile)
statement-fetch fetch example-bank --host chrome --opt base_url=http://127.0.0.1:8765

# Attach to your already-running Chrome (enable chrome://inspect/#remote-debugging once)
statement-fetch fetch example-bank --host chrome-attach --opt base_url=http://127.0.0.1:8765
```

## Plugin API (`API_VERSION = 2`)

`statement-fetch` core is zero-dependency and **target-agnostic**: providers declare any `Target` implementing the open `Target` protocol (`kind`, `display_label`, `to_dict()`), and session hosts declare `target_kind` and register via `statement_fetch.hosts`. Built-in web providers use `WebTarget` + `Page` (with `--host auto` selecting `playwright`); third-party Android, iOS, desktop, or API ecosystems plug in cleanly as separate packages with zero changes to core.

Third-party providers, sinks, and session hosts import from `statement_fetch.api` (or top-level `statement_fetch`) and register via Python entry points:

```toml
[project.entry-points."statement_fetch.providers"]
my-portal = "my_pkg.provider:MyPortalProvider"

[project.entry-points."statement_fetch.sinks"]
my-sink = "my_pkg.sink:MySink"

[project.entry-points."statement_fetch.hosts"]
my-host = "my_pkg.host:MyHostPlugin"
```

- Reference provider: `src/statement_fetch/providers/example_bank.py`
- Reference sink: `src/statement_fetch/sinks/directory.py`
- Built-in hosts: `PlaywrightHostPlugin`, `ChromeHostPlugin`, `CdpChromeHostPlugin`, `AgentDeviceHostPlugin` in `statement_fetch.api`
- Versioning: the entry-point group names (`statement_fetch.providers`, `statement_fetch.sinks`, `statement_fetch.hosts`) and `statement_fetch.api` define the `API_VERSION = 2` compatibility boundary.

## CLI Exit Codes & Manifest Schema

- **Exit codes:** `0` (`EXIT_OK`, ok/empty), `1` (`EXIT_ERROR`, including `host_busy`/`window_closed`), `2` (`EXIT_USAGE`), `3` (`EXIT_LOGIN_TIMEOUT`), `4` (`EXIT_PARTIAL`), `130` (interrupted / Ctrl-C).
- **`manifest.json` (`schema_version = 1`):** `schema_version`, `api_version`, `tool_version`, `created_at`, `provider`, `period_start`, `period_end`, `artifacts[]` (`artifact_id`, `name`, `path` relative to manifest dir, `sha256`, `bytes`, `provider`, `kind`, `period`, `valid`, optional `currency`/`error`/`observed_start`/`observed_end`/`meta`), `skipped[]`, `errors[]`, `coverage`, `timings_s`.

## Development Checks

```bash
make check
```

## Acquisition evidence

Use `Stage.record_coverage(..., account_ref=...)` to record separate account results
for an artifact. When account results differ, the artifact summary remains incomplete and
`by_account` holds the individual results. Reading a manifest leaves the stage
unchanged. Call `Stage.finalize` to update live accounting.

Use `--include-gated-history` only to explicitly opt in to provider-supported
historical retrieval. It is off by default and does not replace confirmation.
