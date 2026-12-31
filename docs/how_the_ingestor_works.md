# How the ingestor works

Think of a hospital reception desk. Every visitor is checked in, written in the register, sent to
the right ward, or turned away with a note saying why. Nobody is lost and nobody is let in twice.

Files in `data/inbox/` are handled oldest first. Each goes through these steps, in `ingest_core.py`:

1. **Is it finished?** A file still being copied keeps changing. The ingestor waits until it has not changed for a few seconds (`is_stable`).
2. **Fingerprint.** It computes a SHA-256 hash: a short code that changes if even one byte changes.
3. **Seen before?** If that content was already accepted, the file goes to `accepted/duplicates/`. It is never loaded twice.
4. **Does it keep the contract?** `formats.py` checks the columns, that every line became one row, and that dates and lab codes are readable. If not: quarantined.
5. **Does it make sense next to what we have?** A file that is older or much smaller than what is loaded, or that would erase much of a column, is **held** until a person approves it with `--reload`.
6. **Load all or nothing.** The load runs inside one database transaction. If anything fails halfway, everything is undone (rollback).
7. **File it away.** Accepted files move to `accepted/` with the fingerprint in the name and are made read-only. The others move to `quarantine/` with a `.reason.txt`.
8. **Write it down.** Every decision is a row in the `ops_file_ledger` table. The Data health tab shows it.

If the fault is ours (a bug, a full disk), the file is not blamed: the run stops, shows the traceback, and leaves the file in the inbox.

Words: *idempotent* means running it twice gives the same result as once. *Quarantine* means set aside, not deleted. *Transaction* means a group of changes that all happen or none do.
