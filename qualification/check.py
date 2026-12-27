"""Regenerate or verify capabilities using a trusted, pristine PaperPull checkout."""

import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
REVISION = "git:84572e30ab228e8557b33b639dd50b33045d2e1e"


def write_index(home, slug, folder):
    # This entry point runs only in a separate interpreter, one provider at a time.
    sys.path[:0] = [str(home / "apps" / slug), str(home / "core")]
    import storage

    spec = storage.SPEC
    (index,) = [
        c
        for c in spec.csv_files
        if c.attr in ("receipt_index_csv", "document_index_csv")
    ]
    paths = storage.Paths(folder, documents_dir=str(folder))
    path = getattr(paths, index.attr)
    pdf = folder / "sample.pdf"
    row = {
        "Account Holder": "Synthetic",
        "Document Date": "2025-02-01",
        "Category": "Statement",
        "Document Title": "Monthly",
        "PDF Filename": pdf.name,
        "PDF Full Path": str(pdf),
        "PDF File Size": str(pdf.stat().st_size),
        "PDF Page Count": "1",
        "Processing Status": "Completed",
        "Account": "Example",
        "Purchase Date": "2025-02-01",
        "Order or Receipt Number": "order1",
        "Receipt Count": "1",
        "Document Type": "Receipt",
        "Receipt Status": "Downloaded",
        "Purchase Type": "Online",
    }
    csv = storage.CsvFile(path, index.columns, once=True)
    csv.append_rows([{k: row.get(k, "") for k in index.columns}])
    if len(csv.read_all()) != 1 or not path.is_file():
        raise ValueError(slug)


def fingerprint(home):
    from statement_fetch.paperpull.catalog import CATALOG, UPSTREAM_VERSION
    from statement_fetch.paperpull.qualification import implementation
    from statement_fetch.paperpull.launch import QUALIFIED

    src = ROOT / "src" / "statement_fetch"
    checks = [
        Path(__file__),
        ROOT / "qualification" / "execution.py",
        ROOT / "tests" / "test_paperpull_qualification.py",
        ROOT / "tests" / "test_paperpull_run.py",
        src / "_pdf.py",
    ]
    for folder in ("archives", "paperpull"):
        checks.extend(sorted((src / folder).glob("*.py")))
    combined = hashlib.sha256()
    for path in checks:
        combined.update(
            path.name.encode()
            + b"\0"
            + hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest()
        )
    if (home / "VERSION").read_text().strip() != UPSTREAM_VERSION:
        raise ValueError("version drift")
    slugs = {p.name for p in (home / "apps").iterdir() if (p / "storage.py").is_file()}
    if slugs != set(CATALOG):
        raise ValueError("provider inventory drift")
    return {
        "version": UPSTREAM_VERSION,
        "revision": REVISION,
        "shared": implementation(home / "core" / "paperpull_core"),
        "checks": "sha256:" + combined.hexdigest(),
        "providers": {
            slug: {
                "schema": p.schema,
                "implementation": implementation(home / "apps" / slug),
                "archive": "discovery_only" if p.shell else "passed",
                "execution": "passed" if slug in QUALIFIED else "unqualified",
            }
            for slug, p in CATALOG.items()
        },
    }


def exercise(home, folder):
    from statement_fetch.demo import DEMO_PDF
    from statement_fetch.archives.reconciliation import reconcile
    from statement_fetch.archives.recovery import assess
    from statement_fetch.paperpull.adapter import scan
    from statement_fetch.paperpull.discovery import discover
    from statement_fetch.paperpull.catalog import CATALOG
    from execution import qualify

    inputs = folder / "upstream"
    for slug, p in CATALOG.items():
        if p.shell:
            continue
        work = inputs / slug
        work.mkdir(parents=True)
        (work / "sample.pdf").write_bytes(DEMO_PDF)
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                "write",
                str(home),
                slug,
                str(work),
            ],
            cwd=work,
            check=True,
            timeout=30,
            env={
                k: v
                for k, v in os.environ.items()
                if k in ("PATH", "SYSTEMROOT", "SystemRoot", "TMP", "TEMP", "TMPDIR")
            },
        )
    sources = discover(inputs)
    if {s.provider for s in sources} != {
        slug for slug, p in CATALOG.items() if not p.shell
    }:
        raise ValueError("discovery mismatch")
    root = folder / "archive"
    for source in sources:
        for event in ("new", "reused"):
            result = reconcile(source, scan, root, local=True)
            if result.reasons or result.counts[event] != 1:
                raise ValueError((source.provider, event, result.reasons))
    report = assess(root, [], rebuild=False, dry=False)
    if report.reasons or report.counts["verified"] != len(sources):
        raise ValueError(report)
    return qualify(home)


def main():
    from statement_fetch.paperpull.qualification import REGISTER

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("--record", action="store_true")
    args = parser.parse_args()
    home = args.upstream.resolve()
    data = fingerprint(home)
    if args.record:
        inputs = [
            data["shared"],
            {k: v["implementation"] for k, v in data["providers"].items()},
        ]
        if (
            "sha256:"
            + hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
            != "sha256:91086c02e4172f15b1d1cc0be06040bb418de8d124c5dcee0edf01603540bf47"
        ):
            raise ValueError("upstream code differs from pinned revision")
        with TemporaryDirectory() as tmp:
            data["selectors"] = exercise(home, Path(tmp).resolve())
        if fingerprint(home) != {k: v for k, v in data.items() if k != "selectors"}:
            raise ValueError("source changed during qualification")
        data["qualified_at"] = datetime.now(timezone.utc).isoformat()
        REGISTER.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf8"
        )
    else:
        prior = json.loads(REGISTER.read_bytes())
        stale = [
            slug
            for slug, entry in data["providers"].items()
            if prior["providers"].get(slug) != entry
        ]
        if stale:
            raise ValueError(("provider drift", stale))
        from statement_fetch.paperpull.launch import QUALIFIED

        expected = {
            "all-default": 12,
            **{
                f"{mode}-{budget or 'default'}": budget or 5
                for mode in ("pilot", "resume")
                for budget in range(6)
            },
        }
        if prior.get("selectors") != {slug: expected for slug in QUALIFIED}:
            raise ValueError("execution evidence missing or inconsistent")
        if data != {
            k: v for k, v in prior.items() if k not in ("selectors", "qualified_at")
        }:
            raise ValueError("shared implementation or checks changed, requalify all")
    print("PaperPull compatibility register matches", data["revision"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["write"]:
        write_index(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
    else:
        main()
