"""Ingest NCBI isolate exports dropped in data/inbox.

python scripts/ingest.py            one pass
python scripts/ingest.py --watch    keep watching (Ctrl+C to stop)
python scripts/ingest.py --status   what happened to each file, and what the warehouse holds
python scripts/ingest.py --reload FILE --by NAME --reason TEXT   load a held or earlier file a person has approved

Exit code: 0 all fine, 1 the run itself failed (see the traceback), 2 a file was quarantined, held or locked.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from amr import config, warehouse  # noqa: E402
from amr.formats import RejectFile  # noqa: E402
from amr.ingest_core import FAILED, Ingestor, Result, make_folders, waiting_files  # noqa: E402

WATCH_EVERY_S = 10


def one_pass(cfg: dict) -> list[Result]:
    """Open the warehouse only while there is work, so the dashboard can read it the rest of the time."""
    make_folders(config.ROOT)
    if not waiting_files(config.ROOT):
        return []
    with warehouse.connect(config.ROOT / cfg["warehouse"]) as con:
        return Ingestor(config.ROOT, con, cfg["limits"]).run_once()


def show_status(cfg: dict) -> None:
    db = config.ROOT / cfg["warehouse"]
    if not db.exists():
        print("no warehouse yet: nothing has been loaded")
        return
    with warehouse.connect(db, read_only=True) as con:
        for sql in (
            'SELECT received_at AS "received (UTC)", status, rows_loaded, file_name, reason FROM ops_file_ledger '
            "ORDER BY received_at",
            "SELECT organism_group, country, count(*) AS isolates, count(*) FILTER (WHERE has_genotype) AS with_genes, "
            "count(*) FILTER (WHERE has_ast) AS with_lab_results FROM dim_isolate GROUP BY ALL "
            "ORDER BY isolates DESC LIMIT 20",
        ):
            print(con.execute(sql).df().to_string(index=False))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--reload", type=Path, metavar="FILE")
    ap.add_argument("--by", default="")
    ap.add_argument("--reason", default="")
    a = ap.parse_args()
    if a.reload and not (a.by.strip() and a.reason.strip()):
        ap.error("--reload needs --by NAME and --reason TEXT")
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ level=%(levelname)s %(message)s")
    logging.Formatter.converter = time.gmtime
    cfg = config.load()
    if a.status:
        show_status(cfg)
        return 0
    if a.reload:
        with warehouse.connect(config.ROOT / cfg["warehouse"]) as con:
            try:
                r = Ingestor(config.ROOT, con, cfg["limits"]).reload(a.reload, a.by, a.reason)
            except RejectFile as e:
                print(f"refused: {e}")
                return 2
        print(f"{r.status} rows={r.rows} {r.file}")
        return 0
    while True:
        results = one_pass(cfg)
        if not results and not a.watch:
            print("inbox is empty: drop NCBI exports into data/inbox")
        for r in results:
            if r.status != "waiting" or not a.watch:
                print(f"{r.status:11s} rows={r.rows:<8d} {r.file}  {r.reason}", flush=True)
        if not a.watch:
            return 2 if any(r.status in FAILED for r in results) else 0
        time.sleep(WATCH_EVERY_S)


if __name__ == "__main__":
    sys.exit(main())
