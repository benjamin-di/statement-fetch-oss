"""Public synthetic tests for pilot windowing and round-robin monthly batching."""
from __future__ import annotations

import json
import stat
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from statement_fetch._batches import (
    CURSOR_FILENAME,
    CURSOR_SCHEMA,
    MAX_CURSOR_BYTES,
    MAX_CURSORS,
    select_window,
)


def test_passthrough_returns_full_range_without_state(tmp_path: Path) -> None:
    out_dir = tmp_path / "never-created"
    got = select_window(
        date(2025, 1, 15),
        date(2025, 4, 10),
        pilot=False,
        batch_months=None,
        root=out_dir,
        provider="example-bank",
        artifacts=("statements",),
        accounts=(),
        advance=True,
    )
    assert got == (date(2025, 1, 15), date(2025, 4, 10))
    assert not out_dir.exists()


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (date(2025, 1, 1), date(2025, 3, 31), (date(2025, 3, 1), date(2025, 3, 31))),
        (date(2025, 1, 15), date(2025, 3, 10), (date(2025, 3, 1), date(2025, 3, 10))),
        (date(2025, 3, 10), date(2025, 3, 20), (date(2025, 3, 10), date(2025, 3, 20))),
        (date(2025, 3, 15), date(2025, 3, 15), (date(2025, 3, 15), date(2025, 3, 15))),
        (date(2024, 1, 1), date(2024, 2, 29), (date(2024, 2, 1), date(2024, 2, 29))),
    ],
)
def test_pilot_selects_clipped_last_calendar_month_without_state(
    tmp_path: Path,
    start: date,
    end: date,
    expected: tuple[date, date],
) -> None:
    out_dir = tmp_path / "pilot-root"
    got = select_window(
        start,
        end,
        pilot=True,
        batch_months=None,
        root=out_dir,
        provider="example-bank",
        artifacts=("statements",),
        accounts=("acct-01",),
        advance=True,
    )
    assert got == expected
    assert not out_dir.exists()


def test_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="after end"):
        select_window(
            date(2025, 3, 2),
            date(2025, 3, 1),
            pilot=False,
            batch_months=None,
            root=None,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=False,
        )

    with pytest.raises(TypeError, match="datetime.date"):
        select_window(
            datetime(2025, 3, 1, 12, 0),
            date(2025, 3, 2),
            pilot=True,
            batch_months=None,
            root=None,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=False,
        )

    with pytest.raises(ValueError, match="mutually exclusive"):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=True,
            batch_months=1,
            root=tmp_path,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=False,
        )

    for bad_n in (0, -1, -12, True, False):
        with pytest.raises(ValueError, match="positive integer"):
            select_window(
                date(2025, 1, 1),
                date(2025, 3, 31),
                pilot=False,
                batch_months=bad_n,
                root=tmp_path,
                provider="example-bank",
                artifacts=("statements",),
                accounts=(),
                advance=False,
            )

    with pytest.raises(ValueError, match="output directory"):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=None,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=False,
        )


def test_round_robin_advances_across_repeated_failures_and_wraps(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    attempted: list[tuple[date, date]] = []

    def simulated_fetch_run(*, fail: bool) -> tuple[date, date]:
        window = select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=out_dir,
            provider="example-bank",
            artifacts=("statements",),
            accounts=("acct-1",),
            advance=True,
        )
        attempted.append(window)
        if fail:
            raise RuntimeError("portal timeout")
        return window

    # Two consecutive failures still advance to different months rather than blocking on March.
    with pytest.raises(RuntimeError, match="portal timeout"):
        simulated_fetch_run(fail=True)
    with pytest.raises(RuntimeError, match="portal timeout"):
        simulated_fetch_run(fail=True)
    ok_win = simulated_fetch_run(fail=False)
    wrap_win = simulated_fetch_run(fail=False)

    assert attempted == [
        (date(2025, 3, 1), date(2025, 3, 31)),
        (date(2025, 2, 1), date(2025, 2, 28)),
        (date(2025, 1, 1), date(2025, 1, 31)),
        (date(2025, 3, 1), date(2025, 3, 31)),
    ]
    assert ok_win == (date(2025, 1, 1), date(2025, 1, 31))
    assert wrap_win == (date(2025, 3, 1), date(2025, 3, 31))

    cursor_file = out_dir / CURSOR_FILENAME
    assert cursor_file.is_file()
    assert stat.S_IMODE(cursor_file.stat().st_mode) == 0o600
    assert set(out_dir.iterdir()) == {cursor_file, out_dir / ".statement-fetch-receipts.lock"}


def test_preview_advance_false_never_writes_or_advances(tmp_path: Path) -> None:
    out_dir = tmp_path / "preview-dir"

    def run(*, advance: bool) -> tuple[date, date]:
        return select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=out_dir,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=advance,
        )

    # Preview before any run does not create root or cursor file.
    assert run(advance=False) == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(advance=False) == (date(2025, 3, 1), date(2025, 3, 31))
    assert not out_dir.exists()

    # Reserve once, then preview repeatedly: stays on February without mutating cursor bytes.
    assert run(advance=True) == (date(2025, 3, 1), date(2025, 3, 31))
    cursor_file = out_dir / CURSOR_FILENAME
    before = cursor_file.read_bytes()
    assert run(advance=False) == (date(2025, 2, 1), date(2025, 2, 28))
    assert run(advance=False) == (date(2025, 2, 1), date(2025, 2, 28))
    assert cursor_file.read_bytes() == before


def test_partial_months_multi_month_cross_year_and_leap_day(tmp_path: Path) -> None:
    # 5 calendar months (Nov 2023 .. Mar 2024) in 2-month slices: 3 slices, newest to oldest.
    out_dir = tmp_path / "multi"
    start = date(2023, 11, 15)
    end = date(2024, 3, 10)
    got = [
        select_window(
            start,
            end,
            pilot=False,
            batch_months=2,
            root=out_dir,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
        for _ in range(4)
    ]
    assert got == [
        (date(2024, 2, 1), date(2024, 3, 10)),
        (date(2023, 12, 1), date(2024, 1, 31)),
        (date(2023, 11, 15), date(2023, 11, 30)),
        (date(2024, 2, 1), date(2024, 3, 10)),
    ]

    # Partition check: slices are contiguous and cover [start, end] with no gaps or overlaps.
    ordered = sorted(got[:3])
    assert ordered[0][0] == start
    assert ordered[-1][1] == end
    for (s1, e1), (s2, _e2) in zip(ordered[:-1], ordered[1:], strict=True):
        assert s1 <= e1
        assert e1 + timedelta(days=1) == s2

    # Leap-year February with 1-month slices.
    leap_dir = tmp_path / "leap"
    leap = [
        select_window(
            date(2024, 1, 1),
            date(2024, 3, 31),
            pilot=False,
            batch_months=1,
            root=leap_dir,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
        for _ in range(3)
    ]
    assert leap == [
        (date(2024, 3, 1), date(2024, 3, 31)),
        (date(2024, 2, 1), date(2024, 2, 29)),
        (date(2024, 1, 1), date(2024, 1, 31)),
    ]

    # N larger than total span produces a single clipped slice.
    wide_dir = tmp_path / "wide"
    assert select_window(
        date(2025, 3, 10),
        date(2025, 3, 20),
        pilot=False,
        batch_months=6,
        root=wide_dir,
        provider="example-bank",
        artifacts=("statements",),
        accounts=(),
        advance=True,
    ) == (date(2025, 3, 10), date(2025, 3, 20))


def test_scope_isolation_and_set_canonicalization(tmp_path: Path) -> None:
    out_dir = tmp_path / "iso"

    def run(
        *,
        start: date = date(2025, 1, 1),
        end: date = date(2025, 3, 31),
        batch_months: int = 1,
        provider: str = "bank-alpha",
        artifacts: tuple[str, ...] = ("statements", "transactions"),
        accounts: tuple[str, ...] = ("acct-1", "acct-2"),
        advance: bool = False,
    ) -> tuple[date, date]:
        return select_window(
            start,
            end,
            pilot=False,
            batch_months=batch_months,
            root=out_dir,
            provider=provider,
            artifacts=artifacts,
            accounts=accounts,
            advance=advance,
        )

    # Advance base scope once -> now points at Feb.
    assert run(advance=True) == (date(2025, 3, 1), date(2025, 3, 31))

    # Reordered / duplicated accounts & artifacts hit the SAME cursor (now Feb).
    assert run(
        provider=" BANK-ALPHA ",
        artifacts=("transactions", "statements", "statements"),
        accounts=("acct-2", "acct-1", "acct-2"),
        advance=False,
    ) == (date(2025, 2, 1), date(2025, 2, 28))

    # Changing any single scope dimension starts independently at the newest slice.
    assert run(provider="bank-beta") == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(accounts=("acct-1",)) == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(accounts=()) == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(artifacts=("statements",)) == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(start=date(2025, 1, 2)) == (date(2025, 3, 1), date(2025, 3, 31))
    assert run(end=date(2025, 3, 30)) == (date(2025, 3, 1), date(2025, 3, 30))
    assert run(batch_months=2) == (date(2025, 2, 1), date(2025, 3, 31))


def test_cursor_file_has_no_raw_identifiers_and_is_bounded(tmp_path: Path) -> None:
    out_dir = tmp_path / "privacy"
    canary_provider = "acme-private-bank"
    canary_accounts = ("SYNTHETIC-ACCOUNT-1111", "ACCT-99887766")
    canary_artifacts = ("tax-certificates", "wealth-statements")

    select_window(
        date(2025, 1, 15),
        date(2025, 6, 30),
        pilot=False,
        batch_months=1,
        root=out_dir,
        provider=canary_provider,
        artifacts=canary_artifacts,
        accounts=canary_accounts,
        advance=True,
    )
    raw_text = (out_dir / CURSOR_FILENAME).read_text(encoding="utf-8")
    for forbidden in (
        canary_provider,
        "acme",
        *canary_accounts,
        "99887766",
        *canary_artifacts,
        "2025-01-15",
        "2025-06-30",
    ):
        assert forbidden not in raw_text

    # Bounded state: writing MAX_CURSORS + 10 distinct scopes caps entries at MAX_CURSORS (LRU eviction).
    for i in range(MAX_CURSORS + 10):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=out_dir,
            provider=f"prov-{i}",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
    data = json.loads((out_dir / CURSOR_FILENAME).read_text(encoding="utf-8"))
    assert data["schema"] == CURSOR_SCHEMA
    assert len(data["cursors"]) == MAX_CURSORS
    assert (out_dir / CURSOR_FILENAME).stat().st_size <= MAX_CURSOR_BYTES


def test_unsafe_paths_and_corrupt_or_unrelated_files_are_rejected_without_clobber(tmp_path: Path) -> None:
    # 1. Symlink root rejected (both existing target and dangling).
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link-root"
    link_dir.symlink_to(real_dir)
    for adv in (False, True):
        with pytest.raises(ValueError, match="symlink"):
            select_window(
                date(2025, 1, 1),
                date(2025, 3, 31),
                pilot=False,
                batch_months=1,
                root=link_dir,
                provider="example-bank",
                artifacts=("statements",),
                accounts=(),
                advance=adv,
            )
    assert list(real_dir.iterdir()) == []

    # 2. Root is a regular file.
    file_root = tmp_path / "not-a-dir"
    file_root.write_text("keep me", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=file_root,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
    assert file_root.read_text(encoding="utf-8") == "keep me"

    # 3. Cursor file is a symlink -> rejected and target untouched.
    sym_dir = tmp_path / "sym-cursor"
    sym_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-touch", encoding="utf-8")
    (sym_dir / CURSOR_FILENAME).symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=sym_dir,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
    assert victim.read_text(encoding="utf-8") == "do-not-touch"
    assert (sym_dir / CURSOR_FILENAME).is_symlink()

    # 4. Cursor path is a directory -> rejected and untouched.
    dir_cursor_root = tmp_path / "dir-cursor"
    dir_cursor_root.mkdir()
    (dir_cursor_root / CURSOR_FILENAME).mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        select_window(
            date(2025, 1, 1),
            date(2025, 3, 31),
            pilot=False,
            batch_months=1,
            root=dir_cursor_root,
            provider="example-bank",
            artifacts=("statements",),
            accounts=(),
            advance=True,
        )
    assert (dir_cursor_root / CURSOR_FILENAME).is_dir()

    # 5. Corrupt JSON, unrelated JSON, bad schema, bad key, bad value, oversized file -> rejected & untouched.
    bad_payloads = [
        b"{not valid json",
        b"\xff\xfe\xfd",
        json.dumps({"unrelated": True}).encode("utf-8"),
        json.dumps(["not", "a", "dict"]).encode("utf-8"),
        json.dumps({"schema": "other.v1", "cursors": {}}).encode("utf-8"),
        json.dumps({"schema": CURSOR_SCHEMA, "cursors": {"not-hex": 0}}).encode("utf-8"),
        json.dumps({"schema": CURSOR_SCHEMA, "cursors": {"a" * 64: -1}}).encode("utf-8"),
        json.dumps({"schema": CURSOR_SCHEMA, "cursors": {"a" * 64: True}}).encode("utf-8"),
        json.dumps({"schema": CURSOR_SCHEMA, "cursors": {}, "extra": 1}).encode("utf-8"),
        b" " * (MAX_CURSOR_BYTES + 1),
    ]
    for idx, payload in enumerate(bad_payloads):
        d = tmp_path / f"bad-{idx}"
        d.mkdir()
        cfile = d / CURSOR_FILENAME
        cfile.write_bytes(payload)
        with pytest.raises(ValueError):
            select_window(
                date(2025, 1, 1),
                date(2025, 3, 31),
                pilot=False,
                batch_months=1,
                root=d,
                provider="example-bank",
                artifacts=("statements",),
                accounts=(),
                advance=True,
            )
        assert cfile.read_bytes() == payload
