# statement-fetch

**Download bank statements, transaction CSVs and broker tax documents from the command line.**

You sign in and complete two-factor authentication in your browser or app.
`statement-fetch` collects the original files, runs basic format checks and saves them
locally with SHA-256 checksums. No LLM or API key is required.

| Supported service | Documents | Sign-in |
| --- | --- | --- |
| [PayPal Personal][paypal] | Monthly statement PDFs and activity CSVs | Browser |
| [Interactive Brokers (IBKR)][ibkr] | Monthly and annual activity PDFs, annual tax ZIPs | Browser |
| [Deutsche Bank Germany][deutsche] | Account and card transactions, Postfach statements and tax documents | Browser |
| [Revolut Personal][revolut] | Current, savings, investment, crypto and commodity statements, annual fee statements | Android with ADB and a share receiver |

## Preview a download

In a Python 3.11+ virtual environment, preview a month of PayPal reports.
This runs without a browser, account or connection to PayPal.

```bash
python -m pip install statement-fetch
statement-fetch fetch paypal --month 2026-11 --dry-run
```

```text
[dry-run] paypal (PayPal) via --host playwright -> https://www.paypal.com/signin
  period=2026-11-01..2026-11-30 artifacts=statement-pdf,activity-csv
```

## Download your own statements

For a browser download, install Chromium support once in the same environment.
Prefer to try it without a financial account? [Use the sample bank](#try-the-sample-bank).

```bash
python -m pip install "statement-fetch[playwright]"
playwright install chromium
```

**[Interactive Brokers][ibkr] · A year of monthly activity statements**

Choose your IBKR region. This example requests just the monthly PDFs for 2025.
Without the artifact filter, the tool also checks for tax forms.

```bash
statement-fetch fetch ibkr --from 2025-01-01 --to 2025-12-31 \
  --opt region=us --artifacts activity-statement-pdf --output-dir ./ibkr-2025
```

**[PayPal Personal][paypal] · A statement PDF and activity CSV**

Pick a completed month and replace the example time zone with your account’s
reporting time zone. PayPal may need a few minutes to generate missing reports.

```bash
statement-fetch fetch paypal --month 2026-11 \
  --opt timezone=America/New_York --output-dir ./paypal-2026-11 --skip-existing
```

Sign in when prompted. Keep a private folder for each account and date range.
If PayPal is still generating a report, repeat the same command later. Keep
`manifest.json` next to the downloads so the tool can check them before reuse.

See the [provider guide][providers] for annual IBKR tax documents, Deutsche
Bank document selection and Revolut Android setup.

## Try the sample bank

![Example Bank demo. Sign in locally, download a statement and transactions, then verify both files offline.](https://github.com/benjamin-di/statement-fetch-oss/raw/v2.33.2/docs/example-bank.gif)

The package includes a local bank with synthetic data. Use a desktop where
Chromium can open a window. [Install browser support](#download-your-own-statements) and activate
the same virtual environment in both terminals.

**Terminal 1** · Start the sample bank.

```bash
python -m statement_fetch.demo --port 8765
```

**Terminal 2** · Fetch the sample month into a fresh folder. Click **Sign in**
when the browser opens. The sample bank requires no credentials.

```bash
statement-fetch fetch example-bank --month 2026-11 \
  --opt base_url=http://127.0.0.1:8765 \
  --output-dir ./demo-statements --skip-existing
```

Open the PDF and compare its closing balance with the final row in the CSV.
Both show **USD 2,500.00**. Run the command again to reuse the files.

```text
demo-statements/
├── .statement-fetch-receipts.json
├── .statement-fetch-receipts.lock
├── example-bank--checking-statement_2026-11.pdf
├── example-bank--checking-transactions_2026-11-01_to_2026-11-30.csv
└── manifest.json
```

The hidden receipt index belongs to this directory. Keep it private with your
downloads. It lets `--skip-existing` check a file after a narrower run or a
failed refresh. A legacy file without a compatible receipt may need a fresh
download for comparison. If a receipt conflicts, keep the original files and
retry in a new folder. Only files in the current manifest are uploaded.

Stop the server with Ctrl-C in terminal 1. Then check the files offline.

```bash
statement-fetch upload ./demo-statements --local-only --json
```

With `--local-only`, nothing is uploaded. Look for `"verified": 2` and `"errors": []`.
This confirms that the files match the manifest. It cannot establish who issued
the documents or whether a portal returned every expected statement.

## Check a collection and recover

Use `statement-fetch providers --json` before signing in. The capabilities
section lists declared formats, account filters and known limits. A provider
marked `live_unverified` has no live verification claim in the catalog.

For a pilot, add `--pilot` to a fetch command. It selects the last calendar
month in the request and the first default artifact type. Use `--artifacts`
to choose one type. Multiple accounts or documents may match. A pilot makes
no claim about earlier months or other artifact types.

```bash
statement-fetch fetch example-bank --from 2026-01-01 --to 2026-11-30 --pilot --dry-run
statement-fetch verify ./demo-statements --json
statement-fetch support ./demo-statements/manifest.json --json
```

To work through a long range, repeat the same command with fixed dates,
`--output-dir`, `--skip-existing` and `--batch-months 1`. Each attempt
advances to the previous month even if sign-in or a download fails. After
the oldest month, the next attempt starts again at the newest. A dry run
previews the next window without advancing it. Coverage and exit status
describe the selected window only. To retry one month immediately, use
`--month` without batching.

The fetch summary counts staged files, including reused files, and
lists recovery steps. Keep the hidden receipt index with your downloads.
The manifest lists only files from the current run. Offline verification
checks receipt digests and available format checks, falling back to the
last manifest for older archives. A restricted PDF or a digest-only result
has limited validation. Preserve changed originals and retry in a new folder.

Only the support report is intended for sharing. It contains counts and
fixed reason codes. Keep manifests, verification results, raw fetch JSON,
debug files and local state private.

## Check a PDF

Run `statement-fetch inspect file.pdf --json` locally. The standard installation
includes pypdf. The `pdf` extra remains available for existing installation scripts.
A readable PDF needs at least one page. Scanned documents can pass without a text
layer. A password-locked PDF is preserved with `restricted: true` because its
pages and account details could not be checked. An invalid download leaves its
destination free for retry. Keep conflicting originals and retry in a fresh folder.

Parsing runs in a separate process with a 64 MiB file limit, 2,000 pages and
10 seconds per inspection. Linux also limits the process to 256 MiB of address
space. A successful structural check cannot prove the document belongs to an
account. Providers check source details where reliable evidence is available.

## Before you sign in

- Enter credentials only on the provider's own page or app. Install only plugins
  you trust. Provider code runs inside your signed-in session.
- The default web host uses an isolated Chromium session. The other [browser
  options][reference] can retain cookies or share a running Chrome session.
- Sign-out is best effort. Check your session on shared devices. Ending Android
  automation does not confirm that Revolut signed you out.
- Use a dedicated folder. On POSIX systems the tool sets the output directory
  to owner-only access, even when it already exists.

## Add a provider

Missing your institution? Use the [Example Bank provider][example] and its
[local browser test][test] as a template. You can [register a provider][reference]
in a separate Python package. Keep statements, cookies and account details out
of bug reports and test fixtures.

[CLI and plugin reference][reference] · [Contributing][contributing] · [Report a security issue][security] · [PyPI](https://pypi.org/project/statement-fetch/) · [MIT license][license]

[providers]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/providers.md
[paypal]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/providers.md#paypal-paypal
[ibkr]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/providers.md#interactive-brokers-ibkr
[deutsche]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/providers.md#deutsche-bank-germany-deutsche-bank
[revolut]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/providers.md#revolut-personal-revolut
[reference]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/docs/reference.md
[example]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/src/statement_fetch/providers/example_bank.py
[test]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/tests/test_demo_e2e_playwright.py
[contributing]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/CONTRIBUTING.md
[security]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/SECURITY.md
[license]: https://github.com/benjamin-di/statement-fetch-oss/blob/main/LICENSE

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
