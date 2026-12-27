"""Reproducible offline evidence for one trusted upstream checkout."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..archives.files import read_file
from .catalog import CATALOG, UPSTREAM_VERSION

REGISTER = Path(__file__).with_name("qualification.json")


def implementation(folder: Path) -> str:
    """Fingerprint app or core code and provider rules, excluding personal data."""
    digest = hashlib.sha256()
    for path in sorted(folder.iterdir()):
        if path.suffix != ".py" and not path.name.endswith("_rules.json"):
            continue
        data = read_file(path, (folder,), 4 * 1024 * 1024).replace(b"\r\n", b"\n")
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(data).digest())
    return "sha256:" + digest.hexdigest()


def register() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(REGISTER.read_bytes())
    return data


def require_execution(home: Path, slug: str) -> None:
    try:
        evidence = register()
        entry = evidence["providers"][slug]
        current = (
            evidence["version"] == UPSTREAM_VERSION
            and entry["schema"] == CATALOG[slug].schema
            and entry["archive"] == "passed"
            and entry["execution"] == "passed"
            and evidence["shared"] == implementation(home / "core" / "paperpull_core")
            and entry["implementation"] == implementation(home / "apps" / slug)
        )
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        current = False
    if not current:
        raise ValueError("qualification_stale")
