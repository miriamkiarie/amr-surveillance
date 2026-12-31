"""File ingestor: the front door for every data file.

For each file in data/inbox, oldest export first:
1. Wait until the file has stopped changing (so half-copied files are never read).
2. Fingerprint it with SHA-256 (so a repeat or a renamed copy is skipped).
3. Read and check it. A file that breaks a rule is quarantined with the reason.
4. Hold it for a person if it is older or much smaller than what is loaded, or would erase much of a column.
5. Load it in one database transaction (all of it lands, or none of it).
6. Move it to data/accepted or data/quarantine. Every decision is in ops_file_ledger.

Only a RejectFile blames the file. Any other error is ours (a bug, a full disk): it stops the run
with its traceback and the file stays in the inbox for the next run.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from . import formats, warehouse
from .config import Limits
from .formats import RejectFile

log = logging.getLogger(__name__)
ALLOWED_EXT = (".csv", ".tsv", ".txt")
KIND = "ncbi_isolates"
FAILED = ("quarantined", "held", "locked")  # someone has to look


class HoldFile(RejectFile):
    """The file is readable but looks wrong next to what is loaded. A person can approve it with --reload."""


@dataclass
class Result:
    file: str
    sha256: str
    status: str  # accepted | duplicate | quarantined | held | locked | waiting
    kind: str = ""
    rows: int = 0
    reason: str = ""


def sha256_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def is_stable(path: Path, min_age_s: float) -> bool:
    """A file is stable when it was last modified at least min_age_s seconds ago."""
    return (time.time() - path.stat().st_mtime) >= min_age_s


def exported_at(path: Path) -> datetime:
    """NCBI puts no export date in the file, so use when it was downloaded: its modified time, in UTC."""
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(tzinfo=None)


def waiting_files(root: Path) -> list[Path]:
    """Files to handle, in no order. Safe to call while another run is moving them."""
    inbox = root / "data" / "inbox"
    return [p for p in inbox.iterdir() if p.is_file() and not p.name.startswith((".", "~$"))]


def oldest_first(files: list[Path]) -> list[Path]:
    """A newer export always lands last, whatever the files are called."""
    return sorted(files, key=lambda p: (p.stat().st_mtime, p.name))


def make_folders(root: Path) -> None:
    for name in ("inbox", "accepted", "quarantine"):
        (root / "data" / name).mkdir(parents=True, exist_ok=True)


class Ingestor:
    def __init__(
        self, root: Path, con: duckdb.DuckDBPyConnection, limits: Limits | None = None, min_age_s: float = 5.0
    ) -> None:
        make_folders(root)
        self.root = root
        self.accepted = root / "data" / "accepted"
        self.quarantine = root / "data" / "quarantine"
        self.con = con
        self.limits = limits or Limits()
        self.min_age_s = min_age_s

    def run_once(self) -> list[Result]:
        results = []
        for path in oldest_first(waiting_files(self.root)):
            started = time.monotonic()
            try:
                r = self._handle(path)
            except PermissionError as e:  # open in Excel, or no access: leave it, carry on with the others
                r = Result(path.name, "", "locked", reason=f"cannot open the file, is it open in Excel? {e}")
            self._report(r, started)
            results.append(r)
        return results

    def reload(self, path: Path, approved_by: str, reason: str) -> Result:
        """Load one file a person has approved, even if it was seen before, is older, or is much smaller.

        The checks on the file itself still apply. The approval is kept in ops_reload.
        """
        if not approved_by.strip() or not reason.strip():
            raise ValueError("a reload needs a name and a reason")
        folder = path.resolve().parent
        if folder not in {(self.root / "data" / d).resolve() for d in ("inbox", "accepted", "quarantine")}:
            raise ValueError("only files in data/inbox, data/accepted or data/quarantine can be reloaded")
        started = time.monotonic()
        sha = sha256_of(path)
        rows = self._load(path, sha, approval=(approved_by, reason))
        if folder != self.accepted.resolve():
            path.with_name(path.name + ".reason.txt").unlink(missing_ok=True)
            self._file_accepted(path, sha)
        r = Result(path.name, sha, "accepted", KIND, rows, f"reload approved by {approved_by}: {reason}")
        self._report(r, started)
        return r

    # ---- one file ------------------------------------------------------------------
    def _handle(self, path: Path) -> Result:
        if not is_stable(path, self.min_age_s):
            return Result(path.name, "", "waiting", reason="still being copied")
        sha = sha256_of(path)
        seen = warehouse.one(self.con, "SELECT status FROM ops_file_ledger WHERE sha256 = ?", [sha])
        if seen and seen[0] == "accepted":
            note = self._file_accepted(path, sha)
            return Result(path.name, sha, "duplicate", reason="same content already loaded" + note)
        try:
            rows = self._load(path, sha)
        except RejectFile as e:
            return self._set_aside(path, sha, "held" if isinstance(e, HoldFile) else "quarantined", str(e))
        note = self._file_accepted(path, sha)
        return Result(path.name, sha, "accepted", KIND, rows, note.strip("; "))

    def _load(self, path: Path, sha: str, approval: tuple[str, str] | None = None) -> int:
        size = path.stat().st_size
        self._check_file(path, size)
        parsed = formats.parse(formats.read_table(path), self.limits)
        when = exported_at(path)
        self.con.execute("BEGIN TRANSACTION")
        try:
            if approval is None:
                self._check_against_loaded(parsed, when)
            rows = warehouse.write_snapshot(self.con, parsed, sha, when, overwrite_newer=approval is not None)
            if approval is not None:
                self.con.execute("INSERT INTO ops_reload VALUES (?, ?, ?, ?)", [sha, warehouse.utcnow(), *approval])
            self._ledger(sha, path.name, size, "accepted", KIND, rows, "")
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return rows

    def _check_file(self, path: Path, size: int) -> None:
        if path.suffix.lower() not in ALLOWED_EXT:
            raise RejectFile(f"extension {path.suffix} not allowed; expected one of {ALLOWED_EXT}")
        if size > self.limits.max_file_mb * 1024 * 1024:
            raise RejectFile(f"file is {size:,} bytes, over the {self.limits.max_file_mb} MB limit")
        if size == 0:
            raise RejectFile("file is empty")
        if not formats.matches(path):
            raise RejectFile("format not recognised from its header; see README 'Run it on real data'")

    def _check_against_loaded(self, parsed: formats.Parsed, when: datetime) -> None:
        loaded = warehouse.newest_export_overlapping(self.con, parsed)
        if loaded and when < loaded:
            raise HoldFile(
                f"this file is from {when:%Y-%m-%d %H:%M} UTC but some of its isolates were already loaded from an "
                f"export of {loaded:%Y-%m-%d %H:%M} UTC. Approve it with --reload if it really is better"
            )
        emptied = warehouse.columns_that_empty(self.con, parsed, self.limits.max_row_drop)
        if emptied:
            raise HoldFile(f"loading this file would erase data we already hold: {', '.join(emptied)}")
        last = warehouse.last_accepted_rows(self.con)
        if last and parsed.rows_in < (1 - self.limits.max_row_drop) * last:
            if warehouse.known_share(self.con, parsed) >= 0.5:  # mostly new isolates means a different search
                raise HoldFile(
                    f"{parsed.rows_in} rows, but the last accepted file had {last}. The download may be cut short. "
                    "Approve it with --reload if it is complete"
                )

    # ---- filing --------------------------------------------------------------------
    def _file_accepted(self, path: Path, sha: str) -> str:
        """Move a loaded file out of the inbox. If it is locked, the next run files it. Returns a note, or ''."""
        target = self.accepted / f"{sha[:16]}_{path.name}"
        if any(self.accepted.glob(f"{sha[:16]}_*")):
            target = self.accepted / "duplicates" / f"{time.time_ns()}_{path.name}"  # kept, never deleted
            target.parent.mkdir(exist_ok=True)
        try:
            shutil.move(str(path), target)
        except PermissionError as e:
            return f"; loaded, but the file could not be moved yet: {e}"
        os.chmod(target, stat.S_IREAD)
        return ""

    def _set_aside(self, path: Path, sha: str, status: str, reason: str) -> Result:
        # the ledger comes first: a crash before the move leaves the file in the inbox, to be handled again
        self._ledger(sha, path.name, path.stat().st_size, status, "", 0, reason)
        target = self.quarantine / path.name
        if target.exists():
            target = self.quarantine / f"{sha[:8]}_{path.name}"
        target.with_name(target.name + ".reason.txt").write_text(f"{status}: {reason}\n", encoding="utf-8")
        shutil.move(str(path), target)
        return Result(path.name, sha, status, reason=reason)

    def _ledger(self, sha, name, size, status, kind, rows, reason) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO ops_file_ledger
                   (sha256, file_name, size_bytes, received_at, status, kind, rows_loaded, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [sha, name, size, warehouse.utcnow(), status, kind, rows, reason],
        )

    @staticmethod
    def _report(r: Result, started: float) -> None:
        level = logging.ERROR if r.status in FAILED else logging.INFO
        log.log(
            level, "file_done status=%s rows=%d seconds=%.2f file=%r reason=%r",
            r.status, r.rows, time.monotonic() - started, r.file, r.reason,
        )  # fmt: skip
