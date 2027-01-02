# Built-in Providers

Sign in and complete two-factor authentication yourself. Each provider then downloads files into a private staging directory. See the [session and file controls](reference.md) for browser choices, validation limits and sign-out behavior.

Run `statement-fetch providers` to list installed providers and `statement-fetch fetch <provider> --dry-run` to inspect targets, artifacts, and options before opening a session.

---

## Interactive Brokers (`ibkr`)

- **Target:** Web (`--host playwright`, `--host chrome`, or `--host chrome-attach`)
- **Portal:** Interactive Brokers Client Portal (`www.interactivebrokers.com` or regional entity host)

### Artifacts

| Artifact | Default | Format | Description |
|---|---|---|---|
| `tax-forms` | Yes | ZIP | Annual Tax Forms & Information Statements bundle (1042-S, CRS, FX, Dividends) |
| `activity-statement-pdf` | Yes | PDF | Official Monthly Activity Statement PDF |
| `activity-statement-annual-pdf` | No | PDF | Official Annual Activity Statement PDF |

### Options

- `region` (default: `global`, choices: `global`, `us`, `hk`, `ie`, `uk`, `ca`, `au`, `sg`, `jp`): Regional IBKR entity portal to open for login. Set this to the regional entity where your account is domiciled so IBKR does not hand off the session to another domain mid-login.

IBKR checks recognizable account and period information in filenames, activity
statement headers and tax form names inside ZIPs. PDF header checks require
the `pdf` extra (included with `playwright`). Unreadable or missing identity
fields provide no confirmation. Review those files before relying on them.

For IBKR and Deutsche Bank turnover exports, `--skip-existing` checks the
previous manifest, account, period and file digest. A conflict leaves the
originals in place. Keep the folder and retry in a fresh one. When a run
returns partial results after a local conflict, use the manifest path it
reports for the successful files.

### Monthly activity statements

For one monthly PDF, choose a completed month and your account’s region.
The explicit artifact filter skips the default tax form check.

```bash
statement-fetch fetch ibkr --month 2026-11 --opt region=us \
  --artifacts activity-statement-pdf --output-dir ./ibkr-2026-11
```

### Annual statements and tax forms

For year-end filing, request the annual activity PDF and the bundle of
available tax forms. The ZIP contents depend on your account.

```bash
statement-fetch fetch ibkr --from 2025-01-01 --to 2025-12-31 --opt region=us \
  --artifacts tax-forms,activity-statement-annual-pdf --output-dir ./ibkr-annual
```

**Expect files for 2024 and 2025 if both are available.** IBKR publishes
some forms after the year ends. For any date range within a single calendar
year, including a single month, the tool checks the previous year too for
both annual document types. A range spanning multiple years checks just
the years it touches.

---

## PayPal (`paypal`)

- **Target:** Web (`--host playwright`, `--host chrome`, or `--host chrome-attach`)
- **Portal:** `www.paypal.com/reports` (personal accounts)

Choose completed calendar months. The tool looks for matching reports in
PayPal’s history, requests missing reports and downloads them when ready.
A date range includes each completed month it touches, even if you select
only part of that month. The current month is skipped.

### Artifacts

| Artifact | Default | Format | Description |
|---|---|---|---|
| `statement-pdf` | Yes | PDF | Monthly account statement PDF ("Statements - monthly and custom") |
| `activity-csv` | Yes | CSV | Monthly activity report CSV (balance-affecting transactions) |

### Options

- `timezone` (default: `UTC`): IANA time zone of your PayPal account (e.g. `UTC`, `America/New_York`, `Europe/Berlin`, `Asia/Tokyo`). Calendar-month boundaries are computed in this time zone and checked against the account time zone reported by PayPal's activity endpoint.
- `report_wait_s` (default: `1200`): Total seconds to wait across artifacts for PayPal to finish generating requested reports before returning partial results.

### Fetch a statement and its activity

```bash
statement-fetch fetch paypal --month 2026-11 \
  --opt timezone=America/New_York --output-dir ./paypal-2026-11 --skip-existing
```

Replace the example zone with the one PayPal reports for your account.
The tool checks it before requesting or reusing reports, even with
`--artifacts statement-pdf`. If the zones differ, check the suggested
`--opt timezone=…` value. If PayPal omits the zone, try again later.

### Backfill and retry

```bash
statement-fetch fetch paypal --from 2025-01-01 --to 2025-12-31 \
  --opt timezone=America/New_York --output-dir ./paypal-2025 --skip-existing
```

PayPal can combine consecutive months into one report. For example, a
full-year request can produce `paypal--statement_2025-01-01_to_2025-12-31.pdf`
and one activity CSV. Existing reports can split the year into smaller ranges.

If a report is pending, rerun the same command later. Keep the private folder
and its `manifest.json` together for that account and batch. With
`--skip-existing`, the tool checks the recorded reporting zone, period,
file format and checksum before reusing local files. These checks cannot
identify the account. Another run can replace the manifest. If a file has
changed or the manifest lacks the zone, keep the old files and use a fresh
output folder.

---

## Deutsche Bank Germany (`deutsche-bank`)

- **Target:** Web (`--host playwright`, `--host chrome`, or `--host chrome-attach`)
- **Portal:** `meine.deutsche-bank.de`
- **Account discovery:** Supports `statement-fetch accounts deutsche-bank`

### Artifacts

| Artifact | Default | Format | Description |
|---|---|---|---|
| `csv` | Yes | CSV | Account turnovers CSV (*Umsätze*) |
| `pdf` | No | PDF | Account turnovers PDF (*Umsätze PDF*) |
| `card_csv` | No | CSV | Credit/virtual card turnovers CSV (*Kartenumsätze*) |
| `postbox_kontoauszug` | Yes | PDF | Postfach monthly statements (*Kontoauszug*) |
| `postbox_kontoabrechnung` | Yes | PDF | Postfach quarterly settlements (*Kontoabrechnung*) |
| `postbox_kontostandsmitteilung` | Yes | PDF | Postfach year-end balance notices (*Kontostandsmitteilung*) |
| `postbox_depot_reports` | Yes | PDF | Postfach depot reports (*Jahresdepotauszug / Berichte*) |
| `postbox_depot_dividends` | No | PDF | Postfach dividend & corporate action advices |
| `postbox_tax_documents` | Yes | PDF | Postfach annual tax certificates (*Erträgnisaufstellung*) |
| `postbox_notices` | No | PDF | Postfach general notices & attachments |

### Options

- `auto_widen` (default: `auto`, choices: `auto`, `true`, `false`): Automatically widen quiet accounts (`-3`/`-6`/`-12` months) and Postfach lookup (`auto` enables widening for `--month` runs and disables it for explicit `--from`/`--to` ranges).

### Example

```bash
statement-fetch fetch deutsche-bank --month 2026-11 --output-dir ./statements
```

---

## Revolut Personal (`revolut`)

- **Target:** Android (`--host agent-device`)
- **App package:** `com.revolut.revolut`

Revolut Personal statement generation runs on an Android device over ADB via the built-in `agent-device` host plugin (`AgentDeviceHostPlugin`).

### Prerequisites (Android + Statement Sink)

1. Connect an Android device with USB debugging enabled and verify `adb devices` shows it.
2. Install `agent-device` on your PATH and run `statement-fetch doctor --host agent-device`.
3. Build and install the minimal share-target receiver app from `android/statement-sink/` so Revolut's Android share sheet can hand exported PDFs/CSVs directly to `statement-fetch` without leaving files in shared Downloads:

```bash
cd android/statement-sink
./build.sh
adb install -r build/statement-sink.apk
```

Revolut exports PDFs and CSVs through **Statement Sink** (`io.github.statementfetch.sink`). The provider taps **Just once** only when Android names Statement Sink as the selected app. The built-in Android host accepts one new matching file directly under `Download/StatementSink/`. Multiple matches stop that export and leave the files on the phone. After validation and staging, the host verifies the phone copy against the staged SHA-256 digest before deleting it. Failed validation leaves the phone copy in place.

For `invest-pdf`, the first three pages must show an unambiguous `Period` range within the selected month that covers every requested day. A full-month statement can satisfy a shorter request. The provider rechecks cached PDFs and downloads a fresh copy when it has only a filename. Other statement formats retain their existing date checks.

### Artifacts

| Artifact | Default | Format | Description |
|---|---|---|---|
| `current-csv` | Yes | CSV | Personal account statement CSV |
| `current-pdf` | Yes | PDF | Personal account statement PDF |
| `savings-csv` | Yes | CSV | Savings statements CSV |
| `savings-pdf` | Yes | PDF | Savings statements PDF |
| `crypto-csv` | No | CSV | Crypto account statement CSV |
| `crypto-pdf` | No | PDF | Crypto account statement PDF |
| `invest-csv` | No | CSV | General Investment account statement CSV |
| `invest-pdf` | No | PDF | General Investment account statement PDF |
| `commodities-csv` | No | CSV | Commodities account statement CSV |
| `commodities-pdf` | No | PDF | Commodities account statement PDF |
| `statement-of-fees` | No | PDF | Annual Statement of Fees PDF |

### Options

- `currencies` (default: `""` = all): Comma-separated ISO-4217 currency codes for Personal statements (e.g. `EUR,USD`).
- `include_closed` (default: `false`): Include closed accounts when exporting Savings statements.
- `session_budget_s` (default: `0` = 1080s): Cooperative session time budget in seconds for multi-month waves.

### Example

```bash
statement-fetch fetch revolut --host agent-device --month 2026-11 --opt currencies=EUR,USD --output-dir ./statements
```
