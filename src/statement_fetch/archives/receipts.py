"""Bounded immutable export batches for rebuilding local custody after journal loss."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets

from .._pdf import validate_pdf_file
from .._staging import open_private_exclusive, publish_exclusive_file
from .acquisition import POLICY, key, source_key
from .files import read_file
from .journal import Journal, _sync_dir
from .models import ArchiveSource


def export(j: Journal, sid: str) -> None:
    folder = j.root / sid
    while rows := j.db.execute(
        """SELECT record_id,component_id,account_ref,version,digest,size,restricted,policy,strong,display_name
           FROM metadata JOIN versions USING(version)
           WHERE sid=? AND exported=0 AND local AND staged='' ORDER BY version LIMIT 128""",
        (sid,),
    ).fetchall():
        raw = json.dumps(
            {
                "format": "archive-receipts-v1",
                "source": sid,
                "versions": [dict(row) for row in rows],
            },
            separators=(",", ":"),
        ).encode()
        final = folder / ("receipts-" + hashlib.sha256(raw).hexdigest() + ".json")
        tmp = folder / (".receipt-" + secrets.token_hex(16))
        try:
            with open_private_exclusive(tmp) as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            try:
                publish_exclusive_file(tmp, final)
            except FileExistsError:
                if read_file(final, (folder,), len(raw)) != raw:
                    raise ValueError("receipt_integrity") from None
            _sync_dir(folder)
        finally:
            tmp.unlink(missing_ok=True)
        with j.db:
            j.db.executemany(
                "UPDATE metadata SET exported=1 WHERE version=?",
                [(r["version"],) for r in rows],
            )


def rebuild(j: Journal, source: ArchiveSource) -> int:
    """Receipts restore local evidence only. Never infer or enqueue remote acceptance."""
    sid = source_key(source)
    folder = j.root / sid
    count = 0
    with j.db:
        j.db.execute(
            "INSERT OR IGNORE INTO sources VALUES(?,?,'',1)", (sid, source.provider)
        )
        for path in folder.glob("receipts-*.json"):
            data = read_file(path, (folder,), 2 * 1024 * 1024)
            if path.name != "receipts-" + hashlib.sha256(data).hexdigest() + ".json":
                raise ValueError("receipt_integrity")
            try:
                batch = json.loads(data)
                if (
                    batch["format"] != "archive-receipts-v1"
                    or batch["source"] != sid
                    or len(batch["versions"]) > 128
                ):
                    raise ValueError("receipt_integrity")
                for r in batch["versions"]:
                    if (
                        not all(
                            re.fullmatch("[a-f0-9]{64}", r[k])
                            for k in ("record_id", "component_id", "digest")
                        )
                        or not re.fullmatch("(?:[a-f0-9]{64})?", r["account_ref"])
                        or r["version"]
                        != key("version", r["component_id"], r["digest"])
                        or type(r["size"]) is not int
                        or r["strong"] not in (0, 1)
                        or not isinstance(r["display_name"], str)
                        or len(r["display_name"]) > 1024
                    ):
                        raise ValueError("receipt_integrity")
                    original = folder / (r["version"] + ".pdf")
                    pdf = read_file(
                        original,
                        (folder,),
                        r["size"] if 0 < r["size"] <= 64 * 1024 * 1024 else 0,
                    )
                    check = validate_pdf_file(original)
                    if (
                        len(pdf) != r["size"]
                        or hashlib.sha256(pdf).hexdigest() != r["digest"]
                        or not check.valid
                        or r["restricted"] != int(check.restricted)
                    ):
                        raise ValueError("archive_integrity")
                    result = j.db.execute(
                        """INSERT OR IGNORE INTO versions VALUES(?,?,?,?,?,?,?,?,?,1,0,'')""",
                        (
                            r["version"],
                            sid,
                            r["record_id"],
                            r["component_id"],
                            r["account_ref"],
                            r["digest"],
                            len(pdf),
                            int(check.restricted),
                            POLICY,
                        ),
                    )
                    count += result.rowcount
                    j.db.execute(
                        "INSERT OR IGNORE INTO metadata VALUES(?,?,?,1)",
                        (r["version"], r["display_name"], r["strong"]),
                    )
            except (KeyError, TypeError, RecursionError, OverflowError):
                raise ValueError("receipt_integrity") from None
    return count
