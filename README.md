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
