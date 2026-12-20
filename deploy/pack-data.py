"""
Package this PC's data for the VM (run on the PC, from the project folder):

    python deploy/pack-data.py            -> %USERPROFILE%/dhan-data.tgz

Contains config.yaml and data/ (the database, encrypted Dhan credentials + key, token, settings, caches).
It holds secrets: it is written to your home folder, never into the project, and must not be committed.

  * The database is copied with SQLite's online backup, so it is consistent even while the app runs.
  * Left out: data/index_options/research (backtest research), data/backups, SQLite -wal/-shm files.
  * In the copy the Index Trading controller is switched OFF, so the VM cannot trade until you turn it on.
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SKIP_DIRS = {DATA / "index_options" / "research", DATA / "backups"}
SKIP_SUFFIXES = (".db-wal", ".db-shm", ".pyc")


def _skipped(p: Path) -> bool:
    return any(d == p or d in p.parents for d in SKIP_DIRS) or p.name.endswith(SKIP_SUFFIXES)


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "dhan-data.tgz"
    if ROOT in out.resolve().parents:
        print("refusing to write the package inside the project folder (it holds secrets)")
        return 1
    cfg = ROOT / "config.yaml"
    db = DATA / "trades.db"
    if not cfg.exists() or not db.exists():
        print("config.yaml or data/trades.db not found")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "trades.db"
        src, dst = sqlite3.connect(f"file:{db}?mode=ro", uri=True), sqlite3.connect(snap)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()

        n = 0
        with tarfile.open(out, "w:gz") as tar:
            tar.add(cfg, arcname="config.yaml")
            tar.add(snap, arcname="data/trades.db")
            for p in sorted(DATA.rglob("*")):
                if not p.is_file() or p == db or _skipped(p):
                    continue
                rel = p.relative_to(ROOT).as_posix()
                if rel == "data/index_options/settings.json":
                    s = json.loads(p.read_text(encoding="utf-8"))
                    s["controller_enabled"] = False
                    body = json.dumps(s, indent=2).encode("utf-8")
                    info = tarfile.TarInfo(rel)
                    info.size = len(body)
                    tar.addfile(info, io.BytesIO(body))
                else:
                    tar.add(p, arcname=rel)
                n += 1
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB, database + {n} files)")
    print("Index Trading controller is OFF in this copy. The file holds secrets: copy it to the VM, then delete it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
