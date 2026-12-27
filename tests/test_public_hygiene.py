"""Generic public-export hygiene and public API contract tests."""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from statement_fetch import api
from statement_fetch.providers.deutsche_bank import DeutscheBankProvider
from statement_fetch.providers.example_bank import ExampleBankProvider
from statement_fetch.providers.ibkr import IbkrProvider
from statement_fetch.providers.paypal import PaypalProvider
from statement_fetch.providers.revolut import RevolutProvider
from statement_fetch.sinks.accounts_library import AccountsLibrarySink
from statement_fetch.sinks.directory import DirectorySink

ROOT = Path(__file__).resolve().parents[1]

# Complete allowlist of files belonging to the public OSS core surface.
PUBLIC_PYTHON_FILES = [
    ROOT / "src/statement_fetch/archives/__init__.py",
    ROOT / "src/statement_fetch/archives/acquisition.py",
    ROOT / "src/statement_fetch/archives/delivery.py",
    ROOT / "src/statement_fetch/archives/files.py",
    ROOT / "src/statement_fetch/archives/journal.py",
    ROOT / "src/statement_fetch/archives/models.py",
    ROOT / "src/statement_fetch/archives/receipts.py",
    ROOT / "src/statement_fetch/archives/reconciliation.py",
    ROOT / "src/statement_fetch/archives/health.py",
    ROOT / "src/statement_fetch/archives/pages.py",
    ROOT / "src/statement_fetch/archives/recovery.py",
    ROOT / "src/statement_fetch/paperpull/__init__.py",
    ROOT / "src/statement_fetch/paperpull/adapter.py",
    ROOT / "src/statement_fetch/paperpull/catalog.py",
    ROOT / "src/statement_fetch/paperpull/cli.py",
    ROOT / "src/statement_fetch/paperpull/launch.py",
    ROOT / "src/statement_fetch/paperpull/qualification.py",
    ROOT / "src/statement_fetch/paperpull/runner.py",
    ROOT / "src/statement_fetch/paperpull/supervisor.py",
    ROOT / "src/statement_fetch/paperpull/discovery.py",
    ROOT / "src/statement_fetch/paperpull/indexes.py",
    ROOT / "src/statement_fetch/paperpull/progress.py",
    ROOT / "src/statement_fetch/__init__.py",
    ROOT / "src/statement_fetch/_agent_device.py",
    ROOT / "src/statement_fetch/_contracts.py",
    ROOT / "src/statement_fetch/_diagnostics.py",
    ROOT / "src/statement_fetch/_helpers.py",
    ROOT / "src/statement_fetch/_pdf.py",
    ROOT / "src/statement_fetch/_archive.py",
    ROOT / "src/statement_fetch/_summary.py",
    ROOT / "src/statement_fetch/_batches.py",
    ROOT / "src/statement_fetch/_receipts.py",
    ROOT / "src/statement_fetch/_playwright.py",
    ROOT / "src/statement_fetch/_registry.py",
    ROOT / "src/statement_fetch/_runner.py",
    ROOT / "src/statement_fetch/_staging.py",
    ROOT / "src/statement_fetch/_validators.py",
    ROOT / "src/statement_fetch/api.py",
    ROOT / "src/statement_fetch/cli.py",
    ROOT / "src/statement_fetch/demo.py",
    ROOT / "src/statement_fetch/providers/__init__.py",
    ROOT / "src/statement_fetch/providers/deutsche_bank.py",
    ROOT / "src/statement_fetch/providers/example_bank.py",
    ROOT / "src/statement_fetch/providers/ibkr.py",
    ROOT / "src/statement_fetch/providers/paypal.py",
    ROOT / "src/statement_fetch/providers/revolut.py",
    ROOT / "src/statement_fetch/sinks/__init__.py",
    ROOT / "src/statement_fetch/sinks/accounts_library.py",
    ROOT / "src/statement_fetch/sinks/directory.py",
]

PRIVATE_MODULES = frozenset({
    "_browse",
    "_common",
    "_script_page",
    "_window_runner",
    "login_service",
    "recorder",
    "validators",
})

PUBLIC_TEST_FILES = [
    ROOT / "tests/test_archive_acquisition.py",
    ROOT / "tests/test_archive_delivery.py",
    ROOT / "tests/test_archive_delivery_wire.py",
    ROOT / "tests/test_archive_v2.py",
    ROOT / "tests/test_archive_files.py",
    ROOT / "tests/test_archive_journal.py",
    ROOT / "tests/test_archive_reconciliation.py",
    ROOT / "tests/test_archive_health.py",
    ROOT / "tests/test_archive_pages.py",
    ROOT / "tests/test_archive_receipts.py",
    ROOT / "tests/test_archive_recovery.py",
    ROOT / "tests/test_paperpull_cli.py",
    ROOT / "tests/test_paperpull_launch.py",
    ROOT / "tests/test_paperpull_run.py",
    ROOT / "tests/test_paperpull_supervisor.py",
    ROOT / "tests/test_paperpull_discovery.py",
    ROOT / "tests/test_paperpull_inventory.py",
    ROOT / "tests/test_paperpull_qualification.py",
    ROOT / "tests/pdf_fixtures.py",
    ROOT / "tests/test_accounts_library_sink.py",
    ROOT / "tests/test_agent_device_host.py",
    ROOT / "tests/test_async_core_and_example.py",
    ROOT / "tests/test_deutsche_bank_extra.py",
    ROOT / "tests/test_ibkr_provider.py",
    ROOT / "tests/test_paypal_provider.py",
    ROOT / "tests/test_pdf_stage.py",
    ROOT / "tests/test_archive_cli.py",
    ROOT / "tests/test_fetch_batches.py",
    ROOT / "tests/test_collection_summary.py",
    ROOT / "tests/test_local_receipts.py",
    ROOT / "tests/test_pdf_validation.py",
    ROOT / "tests/test_public_hygiene.py",
    ROOT / "tests/test_revolut_provider.py",
]

PUBLIC_FILES = [
    ROOT / "LICENSE",
    ROOT / "pyproject.toml",
    ROOT / "docs/providers.md",
    *PUBLIC_PYTHON_FILES,
]

_RFC1918_RE = re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")


def _imported_statement_fetch_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                if mod:
                    targets.add(mod.split(".")[0])
                else:
                    for alias in node.names:
                        targets.add(alias.name.split(".")[0])
            elif mod == "statement_fetch":
                for alias in node.names:
                    targets.add(alias.name.split(".")[0])
            elif mod.startswith("statement_fetch."):
                targets.add(mod.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("statement_fetch."):
                    targets.add(alias.name.split(".")[1])
    return targets


def test_public_core_has_no_rfc1918_iban_or_private_seam():
    for path in PUBLIC_FILES:
        assert path.is_file(), f"Missing expected public file: {path}"
        text = path.read_text(encoding="utf-8")
        assert not _RFC1918_RE.search(text), f"RFC1918 IP literal found in {path}"
        assert not _IBAN_RE.search(text), f"IBAN-like literal found in {path}"
    for path in PUBLIC_TEST_FILES:
        assert not (_imported_statement_fetch_targets(path) & PRIVATE_MODULES), path
        assert path.is_file(), f"Missing expected public test file: {path}"
        text = path.read_text(encoding="utf-8")
        assert not _RFC1918_RE.search(text), f"RFC1918 IP literal found in {path}"
        # Real ISO 13616 IBAN check digits are 02..98; synthetic test IBANs must use 00.
        real_ibans = [m.group(0) for m in _IBAN_RE.finditer(text) if m.group(0)[2:4] != "00"]
        assert not real_ibans, f"Non-synthetic IBAN-like literal found in {path}: {real_ibans}"
    for path in PUBLIC_PYTHON_FILES:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b_private\b", text), f"Public module must not reference _private: {path}"
        bad_imports = _imported_statement_fetch_targets(path) & PRIVATE_MODULES
        assert not bad_imports, f"Public module {path.name} imports private module(s): {sorted(bad_imports)}"


def test_public_plugins_import_exclusively_from_public_api():
    for plugin_path in (
        ROOT / "src/statement_fetch/providers/deutsche_bank.py",
        ROOT / "src/statement_fetch/providers/example_bank.py",
        ROOT / "src/statement_fetch/providers/ibkr.py",
        ROOT / "src/statement_fetch/providers/paypal.py",
        ROOT / "src/statement_fetch/providers/revolut.py",
        ROOT / "src/statement_fetch/sinks/accounts_library.py",
        ROOT / "src/statement_fetch/sinks/directory.py",
    ):
        targets = _imported_statement_fetch_targets(plugin_path)
        assert targets == {"api"}, f"{plugin_path.name} must import exclusively from statement_fetch.api, got {sorted(targets)}"


def test_public_protocols_exit_codes_and_timeout_unit_conventions():
    assert isinstance(ExampleBankProvider(), api.Provider)
    assert isinstance(ExampleBankProvider(), api.TargetResolvingProvider)
    assert isinstance(DeutscheBankProvider(), api.Provider)
    assert isinstance(DeutscheBankProvider(), api.AccountsProvider)
    assert isinstance(IbkrProvider(), api.Provider)
    assert isinstance(IbkrProvider(), api.TargetResolvingProvider)
    assert isinstance(PaypalProvider(), api.Provider)
    assert isinstance(RevolutProvider(), api.Provider)
    assert isinstance(DirectorySink(), api.Sink)
    assert isinstance(AccountsLibrarySink(), api.Sink)
    assert isinstance(api.PlaywrightHostPlugin(), api.HostPlugin)
    assert isinstance(api.ChromeHostPlugin(), api.HostPlugin)
    assert isinstance(api.CdpChromeHostPlugin(), api.HostPlugin)
    assert isinstance(api.AgentDeviceHostPlugin(), api.HostPlugin)

    assert (api.EXIT_OK, api.EXIT_ERROR, api.EXIT_USAGE, api.EXIT_LOGIN_TIMEOUT, api.EXIT_PARTIAL) == (0, 1, 2, 3, 4)

    # Playwright DOM operations use timeout_ms; long-running async operations use timeout_s / login_timeout_s.
    for fn in (
        api.Page.goto,
        api.Page.wait_for_selector,
        api.Locator.click,
        api.Locator.fill,
        api.Locator.select_option,
        api.Locator.press,
        api.Locator.inner_text,
        api.Locator.get_attribute,
    ):
        params = inspect.signature(fn).parameters
        assert "timeout_ms" in params and "timeout_s" not in params, f"{fn.__qualname__} must use timeout_ms"
    assert "timeout_ms" in inspect.signature(api.Click).parameters

    for fn in (api.Page.evaluate, api.Page.download, api.Page.fetch_bytes):
        params = inspect.signature(fn).parameters
        assert "timeout_s" in params and "timeout_ms" not in params, f"{fn.__qualname__} must use timeout_s"
    assert "allowed_hosts" not in inspect.signature(api.Page.fetch_bytes).parameters
    assert "login_timeout_s" in inspect.signature(api.FetchRequest).parameters
    assert "login_timeout_s" in inspect.signature(api.AccountsRequest).parameters
    assert "with_ownership" not in inspect.signature(api.AccountsRequest).parameters

    import statement_fetch

    assert set(statement_fetch.__all__) == {"__version__", "api", *api.__all__}
