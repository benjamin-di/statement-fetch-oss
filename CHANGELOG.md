# Changelog

All notable changes to this project will be documented in this file.

## [3.0.3] - 2027-01-02

### Fixed

- Require the statement period in Revolut investment PDFs to cover every requested day before recording coverage or deleting the phone copy. Recheck cached PDFs and ignore filename-only hints for this format.

### Upgrade

- Action required: none.
- Rollback: Compatible with 3.0.2. Downgrading restores the previous month-only investment PDF check.

## [3.0.2] - 2027-01-02

### Fixed

- Collect Revolut exports only from Statement Sink. Confirm the selected viewer before choosing “Just once” and reject ambiguous downloads.
- Keep phone copies when validation fails. Remove a copy only after its digest matches the staged statement.

### Upgrade

- Action required: none.
- Rollback: Compatible with 3.0.1. Downgrading restores the previous Android download selection and cleanup behavior.

## [3.0.1] - 2027-01-02

### Fixed

- Recognize Android's system app chooser when Revolut opens a statement PDF. Choose “Just once” when Statement Sink is already selected so the download completes without changing the default viewer.

### Upgrade

- Action required: none.
- Rollback: Compatible with 3.0.0. Storage and configuration are unchanged.

## [3.0.0] - 2026-12-27

### Changed

- **Breaking:** Use accounts-library 6.0 or later for new archive deliveries. Configure a persistent source, retain the original source identifier across renames and resolve ambiguous history before retrying held deliveries.
- **Breaking:** Upgrade the private archive journal on the first write. Read PaperPull command results as JSON schema version 2. Read native provider manifests as before.
- Limit pilots and resumes to five upstream items by default. Choose one through five with `--budget` or explicitly use `--all`. Require a qualified upstream installation for external execution.

### Added

- Assess recovery with `paperpull verify --rebuild --dry-run`. Recover independent receipt batches and report untracked originals.
- Resume verification with `--limit` and inspect separate custody, delivery and scan outcomes with `paperpull status --json`.
- Check the compatibility register against a trusted PaperPull checkout and use verified account evidence for eligible IBKR statements.

### Upgrade

- Action required: Stop 2.40 and 2.41 writers, back up the entire private archive while quiesced and verify a separate restored copy. Upgrade the receiver first. Compare offline inventories before enabling uploads. Earlier native-only users have no archive journal to migrate.
- Rollback: Incompatible for upgraded archive journals. Restore a matched pre-upgrade backup only before new writes. After deliveries or deletions, preserve the journal, originals and receipts and recover forward. Native manifests and the stateless login service remain compatible with 2.41.0.

## [2.41.0] - 2026-12-27

### Added

- Opt in to running a separately installed PaperPull 0.82.0 app for Chase, Charles Schwab or Amazon. Preview the plan, run a pilot, resume or explicitly confirm a full collection.
- Reconcile saved files after incomplete or interrupted runs. Keep provider counts separate from archive delivery and portal coverage.

### Fixed

- Avoid falsely reporting an unchanged archive file as modified on Windows when the path and file handle report different timestamps.

### Upgrade

- Action required: none.
- Rollback: Compatible with 2.40.0. Stop external runs before downgrading. The archive format is unchanged. Use paperpull reconcile to process any remaining files.

## [2.40.0] - 2026-12-27

### Added

- Discover and reconcile PaperPull archives through the paperpull command group. Offline compatibility covers 119 implementations and six discovery-only shells at PaperPull 0.82.0.
- Validate PDF snapshots, retain historical versions and recover interrupted delivery to accounts-library 5.1 or later. Archive imports never mark portal synchronization.

### Upgrade

- Action required: none.
- Rollback: Compatible with 2.39.0. Stop reconciliation and keep the new private archive and journal intact. Earlier versions leave them unused.

## [2.39.0] - 2026-12-27

### Changed
- Use pypdf 7.4.2 or later in the 7.x series for PDF validation and text extraction. Apply stream limits through the supported configuration API and respect stricter parser settings.
- Keep the pdf and playwright installation extras available. The base installation includes the PDF parser.

### Upgrade
- Action required: If your environment pins pypdf below 7.4.2, update the pin or install statement-fetch in a separate environment.
- Rollback: Compatible with 2.38.0. Reinstall statement-fetch 2.38.0 with its pypdf dependency below 7. Existing archives and receipt files are unchanged.

## [2.38.0] - 2026-12-27

### Added
- Try one artifact type for the latest requested month with --pilot. Rotate through a fixed range with --batch-months and an output directory.
- Check saved files offline with verify. Generate a separate support report containing only counts and fixed codes.
- See provider limits before signing in and recovery suggestions after a collection.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.37.0. Remove the new command options before retrying on the previous version. Local receipts remain available and the previous version ignores batch progress.

## [2.37.0] - 2026-12-27

### Added
- Keep a private receipt index in persistent output directories. Check existing files against saved evidence across shorter collections, interrupted runs and retries.
- Import compatible receipts from older manifests and keep PayPal report bounds and time zones tied to the saved file. Only the current run appears in its manifest.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.36.1. Keep the hidden index and existing files together. Older versions consult only the latest manifest and can require a fresh output directory for earlier periods.

## [2.36.1] - 2026-12-27

### Fixed
- Keep public validation tests runnable with only the published package. The first public 2.36 release includes bounded PDF checks, restricted validation for encrypted files and provider header checks.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.36.0. Public users can return to 2.35.0 with fewer PDF checks. Existing files and manifest version 1 are unchanged.

## [2.36.0] - 2026-12-27

### Changed
- Validate PDF structure in a bounded worker before publication. Preserve encrypted documents and flag restricted validation.
- Check statement header evidence and reject contradictory downloads without replacing an existing file. Keep valid siblings available for delivery.
- Install pypdf by default. The existing optional dependency group remains available.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.35.0. Existing documents and manifests remain readable. Earlier versions perform fewer validation checks.

## [2.35.0] - 2026-12-27

### Changed
- Collect distinct same-day documents even when portal labels match. Compare fresh bytes before reusing a local download.
- Keep undated or unreadable listing rows visible as incomplete, with separate coverage for accounts that were read successfully.
- Let provider plugins describe listing limits and unresolved account rows with Stage.record_listing_coverage.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.34.1. The manifest remains version 1 and existing downloads stay in place. Earlier collectors can skip replacements by filename.

## [2.34.1] - 2026-12-26

### Fixed
- IBKR checks activity statement filenames and readable PDF headers against the selected account and period, checks tax package names and identified forms, and reselects the requested report after a timeout.
- Deutsche Bank checks turnover exports against the selected account. Conflicting downloads leave the affected period open for retry.
- Local retries of these downloads check the previous manifest and file digest. If a file conflicts or predates these checks, keep the original and retry in a fresh output folder.

### Upgrade
- Action required: none.
- Rollback: Compatible with 2.34.0. That version lacks these identity checks and may reuse an unrelated local file.

## [2.34.0] - 2026-12-26

### Added
- Providers can require a matching SHA-256 digest when reusing staged files and disable automatic filename reuse when adding downloads.

### Fixed
- PayPal checks its reporting time zone before requesting or reusing reports, including PDF-only runs. If the zone is unavailable or differs from the configured one, the run stops.
- PayPal retries with `--skip-existing` check the previous manifest and reuse verified monthly and grouped reports. For older downloads without a recorded zone, keep the originals and choose a fresh output folder.
- The quickstart and provider guide show how to select IBKR monthly PDFs, check annual documents and retry pending PayPal reports.

### Upgrade
- Action required: none.
- Rollback: Compatible with `2.33.3`. That version lacks the PayPal reporting period and reuse checks.

## [2.33.3] - 2026-12-26

### Fixed
- Maintenance release. The public package has no functional change.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.33.2`.

## [2.33.2] - 2026-12-26

### Fixed
- Open the Example Bank PDF in a standard reader and compare its closing balance with the sample CSV.
- Repeat the quickstart with `--skip-existing` and verify the downloads offline. The provider table and CLI reference cover account support, browser choices and the limits of sign-out and validation.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.33.1`.

## [2.33.1] - 2026-12-23

### Fixed
- Maintenance release. The public package has no functional change.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.33.0`.

## [2.33.0] - 2026-12-23

### Added
- `text_states_empty` judges whether visible text says only that there are no documents. `page_states_empty` takes `within` to look at one panel.

### Fixed
- A page that says "no documents available" because it is down, still loading or talking about another list is incomplete instead of empty. An unknown wording is incomplete too.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.32.1`.

## [2.32.1] - 2026-12-22

### Fixed
- Coverage names only the days an export can reach, and a month that has not ended stays open.
- A product screen that is still loading, or shows an error, is incomplete instead of empty.
- An unread page leaves up to three short "no ..." lines, redacted and without digits, in the run's diagnostics.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.32.0`.

## [2.32.0] - 2026-12-22

### Added
- `page_states_empty`, `Stage.artifact_clean` and `Stage.truncate` for providers that need to tell an empty portal list from one that was not read.

### Fixed
- Report a list that never rendered as incomplete instead of "nothing new" with full coverage. A requested account that the portal did not list is incomplete too.
- Enforce `FetchRequest.time_budget_s`: a fetch that overruns is stopped, its staged files are kept and unfinished artifacts are reported incomplete.

### Upgrade
- Action required: None. Runs that could not read a list now end as `partial`.
- Rollback: Compatible with `2.31.1`.

## [2.31.1] - 2026-12-19

### Fixed
- Align bundled IBKR login service default with the documented neutral `global` region unless an explicit `options.region` is provided.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.31.0`.

## [2.31.0] - 2026-12-12

### Added
- Report account-specific coverage and artifact-level delivery failures. Expose gated history through explicit CLI opt-in.

### Fixed
- Keep manifest reads independent of live accounting and preserve request budgets, warnings and download timings across runners.

### Upgrade
- Action required: None.
- Rollback: Compatible with `2.30.2`. Existing collectors can resume with the earlier artifact summary.

## [2.30.2] - 2026-12-12

### Fixed
- Respect sink requests to retain staged files and remove temporary exports after destination read errors.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.30.1`.

## [2.30.1] - 2026-12-10

### Fixed
- Avoid a fake-clock race in `test_agent_device_wait_samples_keep_navigation_trail_and_failed_wait_evidence` on Python 3.11.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.30.0`.

## [2.30.0] - 2026-12-10

### Added
- Bundled providers for Interactive Brokers (`ibkr`, with configurable `region` option), PayPal (`paypal`, with configurable `timezone` option), Revolut (`revolut`), and Deutsche Bank (`deutsche-bank`), plus `docs/providers.md`.
- Public `agent-device` Android host (`AndroidDevice`, `AndroidTarget`, `AgentDeviceHost`) and `android/statement-sink/` helper app for Android providers, plus public provider helpers in `statement_fetch.api`.
- Optional `[pdf]` extra (`pypdf`) for PDF statement validation.

### Upgrade
- Action required: None. Pass `--opt region=<region>` for regional IBKR portals or `--opt timezone=<iana-tz>` for non-UTC PayPal accounts.
- Rollback: compatible; install `2.29.0`.

## [2.29.0] - 2026-12-10

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.28.0`.

## [2.28.0] - 2026-12-10

### Added
- `FetchRequest.time_budget_s`: the seconds a runner gives `provider.fetch` before it stops the run; `None` means no limit.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.27.2`.

## [2.27.2] - 2026-12-10

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.27.1`.

## [2.27.1] - 2026-12-10

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.27.0`.

## [2.27.0] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.26.2`.

## [2.26.2] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.26.1`.

## [2.26.1] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.26.0`.

## [2.26.0] - 2026-12-09

### Added
- Android sessions can open custom-scheme deep links (`AndroidDevice.open_deep_link`); web, file, content and intent URLs are refused.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.25.1`.

## [2.25.1] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.25.0`.

## [2.25.0] - 2026-12-09

### Added
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.24.2`.

## [2.24.2] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.24.1`.

## [2.24.1] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.24.0`.

## [2.24.0] - 2026-12-09

### Added
- `statement-fetch fetch --confirmation-handback` (with `--confirmation-timeout`, default 600 s) lets an attended run wait for the person to clear a mid-run confirmation instead of stopping with `not_requested`. The default stays off.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.23.1`.

## [2.23.1] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.23.0`.

## [2.23.0] - 2026-12-09

### Added
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.22.4`.

## [2.22.4] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.22.3`.

## [2.22.3] - 2026-12-09

### Fixed
- Hosted sign-in window runs that find nothing new (status `empty`, no errors) are treated as clean: they no longer attach the step trail to their diagnostics or keep a host-local failure bundle.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.22.2`.

## [2.22.2] - 2026-12-09

### Fixed
- Maintenance release for private provider modules; the exported core APIs are unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.22.1`.

## [2.22.1] - 2026-12-09

### Fixed
- Downloads that a page opens in a popup no longer time out under the sign-in window host guard: the per-popup guard now reads the popup's main frame id from its target info instead of waiting on the navigation the context route is holding. Host confinement is unchanged.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.22.0`.

## [2.22.0] - 2026-12-09

### Added
- Hosted sign-in window runs can keep a private, host-local failure bundle (diagnostics, frame list, text-free page structure, network flight recorder, screenshot) when they end without a clean result. Opt in with `STATEMENT_FETCH_WINDOW_DEBUG_DIR` pointing at a dedicated directory; the newest five bundles under 24 hours old are kept and nothing is uploaded.

### Upgrade
- Action required: None.
- Rollback: compatible; install `2.21.3`.

## [2.21.3] - 2026-12-08

### Fixed
- IBKR monthly Activity Statement backfills no longer stop after the first PDF: the provider reopens the Run modal (which the portal hides after each "Download PDF") before every further month.

### Upgrade
- Action required: None.
- Rollback: compatible with `2.21.2`.

## [2.21.2] - 2026-12-08

### Fixed
- Bankinter term-deposit exports that span a renewal (`RENOVACAO S/ CAPITALIZACAO` or `C/ CAPITALIZACAO`) pass validation again; the renewal row restates the principal and restarts the balance chain instead of failing with `balance unchanged`.

### Upgrade
- Action required: None.
- Rollback: compatible with `2.21.1`.

## [2.21.1] - 2026-12-08

_Catch-up release syncing the public package with core changes from 2.4.2 through 2.21.0._

### Added
- `ArtifactSpec` metadata fields (`category`, `format`, `gate`, `title`) with validation and `VALID_ARTIFACT_CATEGORIES` / `VALID_ARTIFACT_GATES` exports, plus `ProviderSpec.runner` (also included in `statement-fetch providers --json` and `ProviderSpec.to_dict()`).
- Opt-in mid-run confirmation hand-back contract: `ConfirmationWaiter`, `ConfirmationOutcome`, `ConfirmationInputBlockedError`, `DEFAULT_LOGIN_TIMEOUT_S`, `FetchRequest.confirmation_handback` / `confirmation_timeout_s` / `include_gated_history`, `Stage.wait_for_confirmation()` / `record_confirmation()`, and input blocking on `NativePage` while a hand-back is active.
- `DownloadRefusedError` (subclass of `DownloadTimeoutError` with `reason`) and `LoginRequiredError` (`FetchResult.status="login_required"`).
- Per-file runtime manifest facts on `Artifact` (`title`, `doc_type`, `category`, `scope`, `account_ref`, `mask`, `product`, `facts_missing`), optional redacted `observed` portal inventory (`Stage.observe_*`, forwarded by `AccountsLibrarySink`), per-account coverage attribution (`account_ref`/`account_refs`) and `verified_intervals` on `Stage.record_coverage()`, `Stage.warnings`, and `Stage.add_timing()`.
- Dev/debug CLI and runner flags `--no-logoff` and `--fail-if-logged-out`, `--host-opt reuse_tab=true` on `chrome-attach` (`CdpChromeHost`), and `NativePage` redacted `network-errors.json` flight-recorder output in `--debug-dir`.
- Richer failure diagnostics: separate `milestones` and vocabulary-redacted `ui_probes` rings, plus expanded host-local `--debug-dir` `diagnostics.json` (`"scope": "local"`, up to 256 KiB) while keeping the uploaded payload capped at 4 KiB.

### Fixed
- Preserved failure `last_stage` instead of overwriting it during `logoff`/`validating`, captured failure snapshots on non-ok runs that end without an exception, and enforced UTF-8 byte caps for multi-byte content in `DiagnosticRecorder.to_dict()`.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.4.0` and `v2.4.1`; callers and plugins must stop using newly added opt-in fields or CLI flags first.

## [2.4.1] - 2026-12-06

### Fixed
- Version parity release aligned with the `statement-fetch-login` sidecar image fix (`pypdf` dependency).

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.4.0`.

## [2.4.0] - 2026-12-06

### Added
- Export `statement_fetch.__version__` and add `--version` to the root CLI.
- Include `"version"` in `statement-fetch doctor --json` and `statement-fetch fetch --json` envelopes.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.3.x`.

## [2.3.1] - 2026-12-06

### Fixed
- Synced public overlay changelog and package metadata with `2.2.x` and `2.3.0` releases.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.3.0` and `v2.1.0`.

## [2.3.0] - 2026-12-06

### Added
- Fetch-time `existing_keys` skip contract (`FetchRequest.existing_keys`, `Stage.is_known_existing()` / `Stage.skip_known_existing()`, `already_held:` exhausted skip prefix, and `--existing-keys` / `--existing-keys-file` CLI flags).
- Authoritative statement period verification (`ValidationResult.statement_from` / `ValidationResult.statement_to`) in `Stage.add()` and `Stage.reuse_existing()` that fails closed on period mismatches without restricting observed transaction `date_from` / `date_to` bounds.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.2.x` and `v2.1.0`.

## [2.2.0] - 2026-12-06

### Changed
- Hardened safety boundaries across core staging, hosts, and sinks and removed dead helper modules.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.1.0`.

## [2.1.0] - 2026-12-06

### Changed
- Hardened `CdpChromeHost` and `NativePage(shared_context=True)` to protect unrelated live Chrome tabs, recursively guard nested popups, and shield full async browser teardown on cancellation.

### Added
- Public `AccountsLibrarySink` (`accounts-library` sink entry point) with 32-character bearer token validation, neutral `X-AL-Actor` header support, and verified manifest delivery.
- `AccountValidatingProvider` protocol and `evaluate_large_json()` export in `statement_fetch.api` (UTF-8-safe `chunk_size // 3` slicing).
- `Stage(skip_existing=True)` fallback in `Stage.add()` so providers reuse valid pre-existing files and replace corrupt ones cleanly.

### Fixed
- Preserved staged artifacts and partial `manifest.json` on mid-fetch session/window failures.
- Fixed `_install_host_guard` popup 3xx CDP redirect interception race and rejected in-stage symlink destinations in `Stage.add()`.

### Upgrade
- Action required: none.
- Rollback: compatible with `v2.0.0`.

## [2.0.0] - 2026-12-06

### Changed
- Version parity release aligned with the `2.0.0` CLI entrypoint cutover. **No public API breaking changes** in `statement_fetch.api`, `statement_fetch.cli`, or the public `example-bank` / `dir` / browser host plugins.

### Upgrade
- Action required: none for public API or public CLI callers.
- Rollback: compatible with `v1.3.0`.

## [1.3.0] - 2026-12-06

### Added
- `Stage.finalize()` with monotonic error/unexhausted coverage poisoning, `Stage.error(..., artifact_id=...)`, `FetchResult.coverage`, and persisted `status` in `manifest.json`.
- `cli.py` `period_start`/`period_end`/`coverage` JSON fields, `[provider] stage=uploading` progress markers, injectable `registry` parameters, and opt-in `deliver_on_empty` sink delivery with empty auto-stage cleanup.
- Additive `"code": "invalid"` classification on `iter_verified_manifest_artifacts()` invalid-artifact error entries (preserving the 4-tuple return signature).

### Fixed
- `NativePage.download()` now closes opened popup tabs in a `finally` block on timeout/exception.
- `DirectorySink` rejects symlinked `dest_dir` and dangling target symlinks in Phase 2a.
- `Stage.skip()` removed provider-specific allowlist tokens from the core staging module while keeping `exhausted=True/False` explicit.

### Upgrade
- Action required: none.
- Rollback: compatible with `v1.2.x`.

## [1.2.2] - 2026-12-06

### Fixed
- Synced public overlay package version and changelog metadata with `1.2.x` releases.

### Upgrade
- Action required: none.
- Rollback: compatible with `v1.2.0`.

## [1.2.1] - 2026-12-06

### Fixed
- Fail-closed skip coverage (`_staging.py`, `_runner.py`): `Stage.skip()` now classifies skip reasons via an explicit benign allowlist (with optional `exhausted` override) so transient failures like `download_timeout` or `budget_truncated:*` never synthesize `exhausted=True`; all `write_manifest()` call sites in `_runner.py` now forward `requested_artifacts`.

### Upgrade
- Action required: none.
- Rollback: compatible with `v1.2.0`.

## [1.2.0] - 2026-12-05

### Added
- OSS-safe host-boundary diagnostics (`_diagnostics.py`, `FetchResult.diagnostics`, `Stage.note()`) with automatic breadcrumb recording (capped at 25 steps / 4 KiB) and strict URL/token/IBAN/path redaction.
- Opt-in local CLI `--debug-dir` flag for writing redacted failure diagnostic bundles and `-v`/`--verbose` log level control.

### Fixed
- Emitted `[provider] stage=...` progress markers to stderr even when `--json` is passed (unless `--quiet`).

### Upgrade
- Action required: none.
- Rollback: compatible with `v1.1.0`.

## [1.1.0] - 2026-12-05

### Changed
- **Breaking:** `API_VERSION = 2` replaces `ProviderSpec(login_url=..., allowed_hosts=...)` with `ProviderSpec(target=Target)` (with read-only compatibility properties preserved on `ProviderSpec`). `Provider[TSession]` and `Host[TTarget, TSessionOut]` are now generic so third-party Android, iOS, desktop, or API ecosystems plug in via `statement_fetch.hosts` without changing core.

### Added
- Target-agnostic `API_VERSION = 2` plugin contract: open `@runtime_checkable` `Target` protocol (`kind`, `display_label`, `to_dict()`), `WebTarget` (reserved for `kind="web"`), optional `ProviderSpec.session_type` (with `@runtime_checkable` `Page`), `SessionClosedError` (parent of `WindowClosedError`), `HostBusyError` (`host_busy` status, also raised when a `ChromeProfileHost` profile is locked), and formal `LoginWaiter` protocol.
- `--host auto` default host resolution via `PluginRegistry.default_host_for(target_kind)` and dynamic `statement-fetch host-setup <host>` for any registered host plugin implementing `launch_setup()`.

### Fixed
- `PluginRegistry.default_host_for()` now normalizes `target_kind` casing, skips broken third-party host entry points, and fails closed when multiple non-web hosts register for the same `target_kind`.
- `statement-fetch providers --json` error rows now preserve `target_kind`/`target` keys, and `doctor` prioritizes error messages on failing checks.

### Upgrade
- Action required: plugin authors upgrading from `v0.7.1` (`API_VERSION = 1`) must construct `ProviderSpec(..., target=WebTarget(login_url=..., allowed_hosts=...))` and update custom `Host.open(target)` implementations to accept `WebTarget` (or a custom `Target`).
- Rollback: compatible with `v1.0.0`.

## [0.7.1] - 2026-12-05

### Fixed
- Tightened `_watch_post_login()` parameter annotations in `_runner.py` for strict `mypy>=1.14,<2` compatibility.

### Upgrade
- Action required: none.
- Rollback: compatible with `v0.7.0`.

## [0.7.0] - 2026-12-05

### Added
- Pluggable browser host plugin contract (`HostPlugin` protocol and `statement_fetch.hosts` entry-point group) in `statement_fetch.api` and `PluginRegistry`.
- Built-in `--host chrome` (`ChromeProfileHost`): launches installed Google Chrome/Edge with a dedicated `0o700` persistent profile (preserving browser extensions and trusted-device cookies, full browser-context + CDP `Fetch.enable` confinement, `no_viewport=True`, and `--disable-blink-features=AutomationControlled`), plus `statement-fetch host-setup chrome` for one-time extension setup.
- Built-in `--host chrome-attach` (`CdpChromeHost`): attaches to an already-running Chrome via `DevToolsActivePort` auto-discovery or explicit loopback/TLS `--host-opt cdp_url=...`, with per-tab CDP `Fetch.enable` confinement, scoped `Browser.setDownloadBehavior` that leaves unrelated Chrome downloads untouched, and non-destructive tab-only teardown.
- Host-aware `statement-fetch doctor --host <id>` and `--host` / `--host-opt KEY=VALUE` across `fetch`, `accounts`, and `doctor`.

### Fixed
- `NativePage.download()` now captures downloads triggered inside popup interstitial pages (`target="_blank"` wait pages) and automatically closes download-only popup tabs.
- Fixed a CDP deadlock in `_install_host_guard()` on popup navigations and registered `Fetch.requestPaused` listeners before `Fetch.enable`.

### Upgrade
- Action required: none.
- Rollback: compatible with `v0.5.1`.

## [0.5.1] - 2026-12-05

### Changed
- Broadened package description, CLI help text, and README positioning beyond banking to cover all authenticated document/statement/invoice web portals (insurance, utilities/SaaS billing, payroll/HR, private funds, government/tax, and downstream sinks).

### Upgrade
- Action required: none.
- Rollback: compatible with `v0.5.0`.

## [0.5.0] - 2026-12-05

### Added
- Automated PyPI Trusted Publishing workflow (`pypi.yml`) for release tags.

### Upgrade
- Action required: none.
- Rollback: compatible with `v0.4.1`.

## [0.4.1] - 2026-12-05

### Changed
- Finalized `API_VERSION = 1` public plugin surface (`statement_fetch.providers` and `statement_fetch.sinks`): removed host entry-point plugin surface from v1 (keeping `Host`/`Page`/`PlaywrightHost` for library callers and fakes), aligned `statement_fetch.__all__ == {"api", *api.__all__}`, removed internal helpers from `api.py`, and removed `AccountsRequest.with_ownership` and `PlaywrightHost(use_patchright=...)`.
- Bound `allowed_hosts` directly onto `Page` in `Host.open()` and removed caller-supplied `allowed_hosts` from `Page.fetch_bytes()`.
- `DirectorySink.deliver()` now pre-validates and SHA-256-verifies all planned artifacts before publishing any file (all-or-nothing integrity), writes immutable receipts atomically, and fails on invalid manifest entries or colliding non-files.

### Added
- Shared `ManifestArtifact` and `iter_verified_manifest_artifacts()` manifest verification helper in `statement_fetch.api` (rejects absolute paths and symlinks before `.resolve()`).
- Declarative `Click.force` and `Click.nth` download trigger options.
- Human-mode sink delivery summary and per-file error output for `statement-fetch fetch --upload`.
- Strict `parse_provider_options()` unified across CLI and library runners, plus `ProviderSpec` and `resolve_provider_target` validation.

### Fixed
- All-invalid fetch runs now return `status="error"` (exit `1`) instead of `"partial"` (exit `4`) and do not invoke sinks.
- `Stage.reuse_existing()` checks symlinks before `.resolve()`, deduplicates repeated calls, and unlinks invalid prior files so `--skip-existing` can recover cleanly; `Stage.add()` preserves file extensions on `.part` temp paths.
- `PlaywrightHost.close()` cancels guard tasks and guarantees `sf-pw-dl-*` cleanup via `try/finally` even on cancellation/timeout; `NativePage.download()` sanitizes `suggested_filename`; non-CDP 307/308 redirects track method across hops.
- `allowed_document` rejects empty userinfo and malformed IPv6 URLs without raising; CLI reports saved auto `stage_dir` on Ctrl-C and rejects `--sink-dir`/`--sink-opt` without `--upload` or `--skip-existing` without `--output-dir`.

### Upgrade
- Action required: none.
- Rollback: compatible with `v0.3.0`.

## [0.3.0] - 2026-12-04

### Added
- `ProviderSpec.to_dict()` for JSON-serializable capability discovery (also surfaced in `statement-fetch providers --json`).
- Bounded `validate_zip()` validator (entry count cap, uncompressed size cap, and path-traversal rejection) exported via `statement_fetch.api`.
- Opt-in allowed-host `page.fetch_bytes(..., same_origin_only=False)` (fail-closed against the host's `allowed_hosts`, `mode: 'cors'`, `redirect: 'error'`, streaming `max_bytes` cap).

## [0.2.0] - 2026-12-04

### Added
- Unified async `statement_fetch.api` (`API_VERSION = 1`) plugin contract for `Provider` and `Sink` entry points (`statement_fetch.providers`, `statement_fetch.sinks`).
- Default local Playwright/Chromium browser host with a per-run `0700` download directory and combined context-route + Chromium CDP `Fetch` top-level host and multi-hop redirect confinement.
- Bundled zero-dependency loopback demo portal (`python -m statement_fetch.demo`) and `example-bank` provider + `dir` sink for offline end-to-end testing.
- Isolated `0600` atomic staging (`manifest.json`) with single-pass SHA-256 verification and immutable per-run `dir` sink receipts (`manifest-<run_id>--<provider>.json`).
