# CLI and plugin reference

See the [quickstart](../README.md) for installation and [providers](providers.md)
for supported documents. Use `statement-fetch fetch --help` for filters, date
ranges, confirmation options and host settings.

## Session hosts (`--host`)

`statement-fetch` supports three built-in browser hosts (via the optional `[playwright]` extra, with no required browser extensions or background daemons) plus an Android host (`agent-device` via `adb`):

| Host | Command | Best for | Confinement |
|---|---|---|---|
| `playwright` *(default for web)* | `--host playwright` | Isolated ephemeral Playwright Chromium | Browser context and CDP navigation controls including popups |
| `chrome` | `--host chrome` *(optional `--host-opt profile=<dir>`)* | Installed Google Chrome with a dedicated `0o700` persistent profile (keeps password-manager extensions & trusted-device cookies; no `playwright install chromium` needed) | Browser context and CDP navigation controls including popups |
| `chrome-attach` | `--host chrome-attach` *(optional `--host-opt cdp_url=...`)* | Attaching to your already-open Chrome via `chrome://inspect/#remote-debugging` (auto-discovers `DevToolsActivePort`, leaves Chrome running) | Tab-scoped CDP `Fetch.enable` (main tab + 3xx redirects + `fetch_bytes`; shares your live Chrome context) |
| `agent-device` *(default for Android)* | `--host agent-device` *(optional `--host-opt serial=...`)* | Android mobile apps over `adb` + `agent-device` (e.g. `revolut`) | Package-allowlist foreground gating + flock device exclusion |

```bash
# Check host readiness (does not require bundled Chromium for chrome / chrome-attach)
statement-fetch doctor --host chrome
statement-fetch doctor --host chrome-attach

# Optional one-time setup for --host chrome (install password-manager extensions into the dedicated profile, then close Chrome)
statement-fetch host-setup chrome

# Run the local sample bank in a separate terminal first (see the README).
# Run with installed Chrome (persistent dedicated profile)
statement-fetch fetch example-bank --host chrome --opt base_url=http://127.0.0.1:8765

# Attach to your already-running Chrome (enable chrome://inspect/#remote-debugging once)
statement-fetch fetch example-bank --host chrome-attach --opt base_url=http://127.0.0.1:8765
```

The isolated and dedicated web hosts restrict top-level navigation, HTTP redirects,
popups and `fetch_bytes()` to `WebTarget.allowed_hosts` using Chromium CDP and context
routing. These controls do not sandbox plugin code. Attached Chrome shares a browser
context and limits navigation controls to the attached tab. Custom hosts are responsible
for their own controls.

After detecting sign-in the runner normally attempts provider logoff in cleanup,
including on download errors. The attempt can time out or fail. The runner also
attempts to close the session host. Check the provider directly if sign-out matters.

## Files and delivery

The stage stores downloads in a private directory (POSIX mode `0700`).
Each file uses its declared validator, which defaults to checking for nonempty
content. Built-in checks cover PDF, CSV, JSON and bounded ZIP archives. For example,
the PDF check looks for file markers and does not parse every page.

Use `--output-dir` to choose a stage. With `--skip-existing`, cooperating providers
can reuse matching files there. Use a new folder for a different account or to
replace an older sample. Each run can update `manifest.json`.

To copy the sample files and keep a separate receipt in a local archive, run
the following commands after the quickstart.

```bash
statement-fetch upload ./demo-statements --sink dir --sink-dir ./archive
statement-fetch upload ./archive/manifest-*.json --local-only --json
```

The directory sink verifies the staged files against the manifest before copying.
To deliver during a fetch, add `--upload --sink dir --sink-dir ./archive`.
Keep the destination separate from the stage.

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

For reports whose filenames alone cannot establish a match, check their
metadata before calling `Stage.reuse_existing(..., expected_sha256=digest)`.
If validation or the digest check fails, this returns `None` and leaves the
file in place. Use `reuse_on_collision=False` with `Stage.add` or
`Stage.add_bytes` to refuse a file that appears during the download, even
when the user selected `--skip-existing`.

## CLI Exit Codes & Manifest Schema

- **Exit codes:** `0` (`EXIT_OK`, ok/empty), `1` (`EXIT_ERROR`, including `host_busy`/`window_closed`), `2` (`EXIT_USAGE`), `3` (`EXIT_LOGIN_TIMEOUT`), `4` (`EXIT_PARTIAL`), `130` (interrupted / Ctrl-C).
- **`manifest.json` (`schema_version = 1`):** `schema_version`, `api_version`, `tool_version`, `created_at`, `provider`, `period_start`, `period_end`, `artifacts[]` (`artifact_id`, `name`, `path` relative to manifest dir, `sha256`, `bytes`, `provider`, `kind`, `period`, `valid`, optional `currency`/`error`/`observed_start`/`observed_end`/`meta`), `skipped[]`, `errors[]`, `coverage`, `timings_s`.

## Acquisition evidence

Use `Stage.record_coverage(..., account_ref=...)` to record separate account results
for an artifact. When account results differ, the artifact summary remains incomplete and
`by_account` holds the individual results. Reading a manifest leaves the stage
unchanged. Call `Stage.finalize` to update live accounting.

Use `--include-gated-history` only to explicitly opt in to provider-supported
historical retrieval. It is off by default and does not replace confirmation.

## Import a PaperPull archive

Use the base statement-fetch package to collect PDFs already saved by PaperPull.
The archive adapter reads data files only. PaperPull keeps control of portal access.
The catalog is pinned to PaperPull 0.82.0. Offline discovery and normalization
cover 101 document, four account-aware and 14 receipt implementations. Six
additional declarations are discovery-only shells. Upstream test maturity and
live collection are separate from archive compatibility.

`paperpull list --json` reports the upstream revision and the archive and
execution qualifications separately. The register is tied to upstream commit
`git:84572e30ab228e8557b33b639dd50b33045d2e1e`. An external launch checks the
selected app and shared core against that register. A mismatch disables
execution. You can still import existing archives offline. This check does
not establish that an installation is trustworthy.

From the source tree, use `uv run python qualification/check.py /path/to/paperpull`
to check for drift. To reproduce the evidence, add `--record` using a pristine,
trusted checkout of the pinned revision. This runs the upstream storage
writers in separate processes with synthetic originals and checks discovery,
acquisition, replay and verification. It also runs the three qualified
providers' selection commands against synthetic lists without signing in.
The test covers file compatibility and selection limits. It cannot prove
that a live portal still works or that a listing is complete.

```bash
statement-fetch paperpull list
statement-fetch paperpull list --root ./historical
statement-fetch paperpull doctor --root ./historical
statement-fetch paperpull import --root ./historical --all --dry-run
statement-fetch paperpull import --root ./historical --all --archive ./originals
statement-fetch paperpull reconcile --root ./historical --all --archive ./originals
statement-fetch paperpull status --archive ./originals --json
statement-fetch paperpull verify --archive ./originals --all
```

Use an installation directory, historical output directory or a known index
filename. Select one exact `--provider` or `--source` instead of `--all` to narrow
the import. Discovered source IDs depend on the index location. For a stable
identity across moves, configure each installation and profile before the first
import. Store this TOML privately and pass `--config sources.toml` or set
`STATEMENT_FETCH_PAPERPULL_CONFIG`.

```toml
[[sources]]
id = "primary-chase"
type = "paperpull"
provider = "chase"
profile = "primary"
index_root = "/archives/chase/output"
document_roots = ["/archives/chase/documents"]

[[sources.path_maps]]
from = 'C:\Documents\Chase'
to = "/archives/chase/documents"
```

Use `index` with an absolute CSV path for a renamed index. Keep each profile's
index and permitted document roots narrowly scoped. Only approve files that
the corresponding profile may read and send. Mount a NAS archive locally and
map its previous absolute path to a permitted folder. Relative paths start at
the index directory. Links, ambiguous paths and traversal are rejected.

Delivery requires a configured source. Keep its ID and profile stable. Before
renaming either, copy the opaque source ID printed by `paperpull list` into
`persistent_id` in the original source block. Preserve that value across moves.
Never reuse it for another installation. An account nickname is display evidence
and can change independently of a statement's identity.

For accounts-library 6.0 or later, set `STATEMENT_FETCH_AL_URL` to its HTTPS
ingestion address, `STATEMENT_FETCH_AL_TOKEN` to the person-bound token,
`STATEMENT_FETCH_PERSON` to the actor and `STATEMENT_FETCH_AL_LEDGER` to the
target ledger (default `financial`). Keep secrets out of the TOML and command
line. The doctor command prints an opaque v2 routing selector only for
a verified IBKR Activity Statement. The CSV must identify the matching
completed progress entry by document key. Its full account ID and both
account labels must agree with a unique labelled account on the first PDF
page. The receiver independently checks the original PDF and the actor's
current mapping. Missing, conflicting or masked account evidence cannot
authorize automatic filing. Files without verified account evidence go to
private review. No archive action marks portal coverage.

```bash
statement-fetch paperpull import --config sources.toml --all --upload
statement-fetch paperpull reconcile --config sources.toml --all --limit 100 --json
statement-fetch paperpull status --json
```

Upgrade the receiver first. Pause old writers and back up the entire private
archive with its pending PDFs before switching clients. The first write saves
a checked v1 database backup and atomically upgrades the active journal. Use
the new reader for status and verification. The old reader cannot interpret it.
The backup of the database alone cannot restore local files. Before new writes,
restore only a complete matched backup. After new deliveries, repair forward
to preserve subsequent deletions, receipts and pending files.

Before sending a PDF, the client queries the authenticated archive v2 receipt
endpoint. It can recover a lost acknowledgement even after a route changes.
An old server or ambiguous historical match leaves the snapshot pending.
There is no fallback to older upload protocols. Reconcile an unresolved legacy
request from the original source. Keep unknown or conflicting versions for
manual investigation. Automatic runs leave conflicted deliveries on hold.
After resolving a conflict, use `reconcile --source <id> --retry-held`. This
rechecks the receiver and retains any continuing hold. Never recreate a purged document by changing a label.

Direct upload retains pending snapshots until a matching acknowledgement or
suppression. Add `--archive` to keep permanent copies too. The journal lives in
that directory or, for direct upload, in `~/.local/state/statement-fetch/paperpull`.
Set `--state-dir` or `STATEMENT_FETCH_PAPERPULL_STATE` to select the same journal
on future runs. Keep it on private local storage outside every input tree.
Use mode 0700 on Unix or an owner-only Windows ACL. Only open trusted journals.
Back up the entire directory, including pending snapshots and private receipt
batches with original display names.

Reconciliation always restores the saved local and upload destinations.
An explicit import without `--upload` stays offline. Schedule the reconciliation
command with a delay between runs. Each invocation scans bounded indexes and
limits expensive acquisitions and delivery attempts per source. Exit 4 means
partial results. Review the reason codes and retry after resolving them.
Exit 2 indicates invalid configuration or usage. Cancellation returns 130.
Preview validates inputs without contacting the server or persisting state.
Use `reconcile --full --limit 100` to recheck upstream bytes even when file
metadata matches. Use `verify --limit 100` to check retained originals and
pending copies offline. Both resume an interrupted pass in the same private
journal. A pass compares the inventory again at completion and queues new
and changed items. Repeat the same command when `work_limit` is reported.
The private queue temporarily holds the source references needed to resume.
Keep the journal and its backups private. Recovery assessment and rebuild
always inspect all receipt batches.

PaperPull commands emit JSON schema version 2. Use `status --json` to check
each source's attempts, last success, local custody and delivery destinations.
A successful scan cannot clear an outstanding local integrity failure. Run
verification again after restoring a damaged original. Source and destination
identifiers are opaque. Archive success never establishes portal coverage.
Verification inventories physical PDFs, journal records and immutable receipt
batches independently. After stopping writers, preserve the complete archive.
Assess recovery before making changes.

```bash
statement-fetch paperpull verify --archive ./originals --rebuild --dry-run --json
statement-fetch paperpull verify --archive ./originals --rebuild --json
statement-fetch paperpull verify --archive ./originals --json
```

The preview does not create a journal or repair files. Version 2 batches
carry the source, provider, identity, digest, validation policy and evidence.
For version 1 receipts without provider information, supply the original
`--config` with the same source IDs. No upstream index is needed. Recovery
validates each surviving copy independently. Exit 4 means unresolved
evidence remains, even if other records were recovered. Preserve orphan
PDFs and interrupted snapshots. Restore a matching backup for missing
receipts, direct-only pending work or a damaged journal. Local receipts
cannot restore remote acknowledgements. Reimport with the same scope to
reconcile uncertain remote acceptance.

The importer preserves prior versions and never deletes an original because a
row disappeared. Encrypted PDFs remain restricted. The local limit is 64 MiB
and the upload limit is 32 MiB. Companions such as CSVs are reported separately.
Check PaperPull for missing, waiting or conflicting records. Preserve a damaged
copy for inspection and restore from backup before retrying. No order history
or unverified filename is proof of a statement.

## Run an external PaperPull app

Only `paperpull run` starts an external process. It is disabled by default.
The first release supports exactly `chase`, `schwab` and `amazon`. The larger
archive catalog is unchanged. Qualification covers the command line and
offline archive behavior. Live sign-in and provider availability depend on
PaperPull and the institution.

1. Prepare a trusted, separate PaperPull **0.82.0** checkout. Use its own
   setup to install an app environment in `apps/<slug>/.venv` or the shared
   `gui/.venv`. Open and sign in to the right profile using PaperPull.
2. Use a private source TOML as in the archive example. Match the profile
   exactly. Either `primary` or `default` selects `config.json`. Use only one.
   A named profile selects `config.NAME.json`. Give each profile its own output
   directory, browser profile and port. Specify `output_dir` in the app config
   as an absolute path or a path relative to its app folder. It must match
   the catalog index directory in the TOML. Avoid links and renamed indexes.
3. Enable execution only for the intended shell or job. Point the home
   variable at the checkout containing `VERSION`, `apps` and `gui`. Treat it
   and its environments as executable code. Version checks do not authenticate
   a checkout. Never point this variable at an archive received from someone else.

```bash
export STATEMENT_FETCH_PAPERPULL_HOME=/opt/paperpull
export STATEMENT_FETCH_PAPERPULL_CONFIG=/private/sources.toml
export STATEMENT_FETCH_PAPERPULL_EXECUTE=1

statement-fetch paperpull run chase --profile primary --dry-run
statement-fetch paperpull run chase --profile primary --pilot --archive ./originals
statement-fetch paperpull run chase --profile primary --resume --archive ./originals --json
unset STATEMENT_FETCH_PAPERPULL_EXECUTE
```

Omit the profile only when one configured source matches. The default is a
pilot. Pilot and resume default to five documents or orders. A smaller
configured pilot count is respected. Use `--budget 1` through `--budget 5`
to set an explicit collection limit. A zero or oversized configured pilot
count stops the launch. **`--all` confirms a full download for the selected profile** and passes
PaperPull's confirmation flag. The archive `--limit` bounds reconciliation
work only. A pilot may still reconcile older files in that profile. Preview
checks the launch plan without running the app, writing state or testing login.

Use `--archive`, `--upload` or both for the first run. Reuse the same journal
on subsequent runs. Like `reconcile`, `run` resumes saved upload destinations.
For offline-only work use `import` without `--upload`. The app runs without
console input. Its logs stay with PaperPull. The launcher discards raw output,
accepts only counts marked for this run and never passes library credentials
through the child environment. It does not sandbox the app or control its browser.

The provider timeout defaults to 900 seconds (`--timeout 1` through
`--timeout 3600`). Cleanup and reconciliation follow the provider timeout.
Exit 4 means collection or reconciliation needs attention, even if some files
were saved. Cancellation returns 130 after reconciling available files. After
a forced shutdown use `paperpull reconcile` with the same config and journal
before deciding whether to resume. Archive acceptance never updates portal
coverage. The JSON `execution` object reports provider status separately from
archive `counts` and `reasons`. A completed batch can still have unknown
listing completeness and remaining work. Preview reports the collection
budget, archive limit and saved delivery scope. Concurrent launches sharing
output trees, browser profiles or a configured browser endpoint are refused.
Only a private snapshot of the validated configuration is passed to the app.

PaperPull is an independent project distributed under its own license.
The archive reader does not import provider code. Only the optional external
runner and the developer qualification command execute separately supplied
PaperPull code. Neither installs or updates PaperPull.
