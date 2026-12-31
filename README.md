# AMR surveillance: which resistance is rising, and can we trust the number?

[![ci](https://github.com/miriamkiarie/amr-surveillance/actions/workflows/ci.yml/badge.svg)](https://github.com/miriamkiarie/amr-surveillance/actions/workflows/ci.yml)

Bacteria that resist antibiotics are tracked by sequencing them and by testing them in the lab.
NCBI Pathogen Detection publishes both for isolates from all over the world. This project loads
those exports, explains what the genes mean in plain words, and shows trends with honest
uncertainty: every percentage comes with a 95% range, and years with fewer than 30 isolates are
drawn hollow so nobody over-reads them.

**The result in one line:** in Kenya's public records, the share of *E. coli* carrying an ESBL gene goes from about 3% in 2016
to 85% in 2019. Most of that jump is probably about who uploaded samples, not about real spread, and the dashboard says so.

**What it shows I can do:** build a file pipeline that refuses bad data and explains why, model it in a warehouse, and
report numbers with their uncertainty. The reasons behind each choice are in [docs/decisions.md](docs/decisions.md).

```mermaid
flowchart LR
  A[NCBI export] --> B[Inbox]
  B --> C{Finished, new,<br/>follows the rules?}
  C -- broken --> Q[Quarantine + reason]
  C -- suspicious --> H[Held for a person]
  C -- yes --> D[(DuckDB<br/>isolates, genes, lab results)]
  D --> E[Rates with 95% range]
  E --> F[Dashboard]
  C --> L[Ledger of every decision]
```

## Where things are

| Folder | What it holds |
|---|---|
| `src/amr/ingest_core.py` | The ingestor: stable-file check, fingerprint, hold or quarantine with a reason, all-or-nothing load, filing |
| `src/amr/formats.py` | Reads a file, checks it against the contract, turns it into clean tables. `parse` touches no files and no database |
| `src/amr/warehouse.py` | Table layout, connections (one writer or many readers), and the one function that writes a snapshot |
| `src/amr/genes.py` | Simplified map from gene name to drug family (for example blaCTX-M to ESBL) |
| `src/amr/stats.py` | Wilson 95% interval |
| `src/amr/marts.py` | Gene prevalence by year, lab resistance by year, gene versus lab agreement |
| `app/dashboard.py` | Summary, Lab resistance, Genes found, Gene vs lab check, Data health |
| `configs/amr.yaml` | What the dashboard shows first, the small-sample cut-off, and how much bad data a file may hold |

## Set up (PowerShell, inside this folder)

    uv venv --python 3.12 .venv
    uv pip install --python .venv\Scripts\python.exe --require-hashes -r requirements-dev.lock
    .venv\Scripts\python.exe -m pytest -q          # 47 tests

On Mac or Linux, use `.venv/bin/python` wherever you see `.venv\Scripts\python.exe`.

In VS Code, use the Run and Debug panel (Ctrl+Shift+D); the configurations are numbered.

## Run it on real data

1. In NCBI Pathogen Detection, Isolates Browser, filter to Location Kenya. Turn on the columns `Collection date`, `AMR genotypes` and `AST phenotypes`, then download as CSV or TSV.
2. Copy the file into `data\inbox\` and run `.venv\Scripts\python.exe scripts\ingest.py`
3. `.venv\Scripts\python.exe -m streamlit run app\dashboard.py` (the dashboard computes its tables when it opens, so there is no build step)

**What a file must have:** isolate, organism group, collection date, location, AMR genotypes and AST phenotypes. A new
record replaces the old one completely, so a file without one of these would erase good data. NCBI's FTP metadata TSV
has no organism group column, so it is refused with that reason.

**Do not open the CSV in Excel and save it.** Excel rewrites dates such as `2012-07`, and the file will be refused.

| Status | What it means | What to do |
|---|---|---|
| accepted | Loaded | Nothing |
| duplicate | This exact content is already loaded | Nothing |
| held | Readable, but older or much smaller than what is loaded, or it would erase much of a column. It waits in `data\quarantine\` | Read the reason. If the file is right: `scripts\ingest.py --reload "data\quarantine\FILE.csv" --by NAME --reason "why"` |
| quarantined | Breaks a rule. The reason is beside it in `data\quarantine\` | Download it again |
| locked | Another program has it open | Close Excel and run again |

`--reload` also restores an earlier file from `data\accepted\`. Who approved it and why is kept in the table `ops_reload`.
The export date is the file's modified time, because NCBI puts none in the file. Copy files, do not re-save them.

**Exit codes:** 0 all fine, 1 the run itself failed (traceback shown, file still in the inbox), 2 a file needs a person.
Each run logs rows in, rows written, null rates and seconds to stderr. To keep it: `scripts\ingest.py 2>> data\ingest.log`

## Upgrading an old warehouse

Version 0.4.0 changed the tables, and it refuses a warehouse built by an older version. Rename
`data\warehouse\amr.duckdb`, copy your original downloads into `data\inbox\`, and run the ingest again.

## Real result: Kenya, NCBI Isolates Browser export (run 22 Dec 2026)

- 8,920 isolates, all Kenya. 8,399 have a usable collection year, 8,721 carry at least one listed gene, 15 have lab (AST) results.
- **E. coli and Shigella with an ESBL (CTX-M) gene:** about 2% to 3% in 2015 and 2016 (n = 599 and 1,115), 85% in 2019 (1,026 of 1,210; 95% range 83% to 87%), 91% in 2020, then 66% in 2023 (56 of 85; 55% to 75%).
- **Klebsiella pneumoniae with a carbapenemase gene:** 30% in 2015 (20 of 66), 8% in 2019 (34 of 439), 1% in 2023 (2 of 303).
- Most common gene families: other beta-lactamases, tetracycline, aminoglycoside, trimethoprim, sulfonamide, fluoroquinolone, then ESBL (CTX-M) in 2,971 isolates.
- **How to read it:** the jump from 3% to 85% almost certainly reflects which hospitals and studies uploaded samples each year, not a real change across Kenya. NCBI isolates are not a random sample. Say this every time you show these numbers.
- 47 isolates dated 1905 (a placeholder) are treated as unknown year. The headline quotes the latest year with at least 30 isolates, never a year with 1.
- 15 lab results are too few to test genes against the lab; the Gene vs lab tab says so.

## How changes get shipped (CI/CD)

```mermaid
flowchart LR
  P[Push] --> C[Style, security scan,<br/>tests, known-vulnerability check]
  C -- all pass --> B[Build the image]
  B --> T[Start it and try it]
  T -- main branch only --> R[(Image store,<br/>tagged with the commit)]
  C -- any fail --> X[Stop]
  T -- fail --> X
```

The steps are in [.github/workflows/ci.yml](.github/workflows/ci.yml). The trial run loads an empty inbox, draws the dashboard page and checks that the server answers. It holds no real data, so it proves the app starts, not that the numbers are right. The tests do that part.
The image that was tried is the one that gets published, as `ghcr.io/miriamkiarie/amr-surveillance`, tagged `latest` and `sha-` plus the first
12 characters of the commit. To go back to an older version, run the older tag. Nothing is deployed to a public website: the pipeline stops at a ready-to-run image.

To run it with Docker, using your own `data` folder:

    docker build -t amr .
    docker run --rm -p 127.0.0.1:8501:8501 -v "${PWD}/data:/app/data" amr

Then open http://127.0.0.1:8501. To load files first, add `python scripts/ingest.py` to the end of the second command.

## What was and was not run

- Tests (47), ruff and bandit pass on Linux with the locked packages. Version 0.4.1 has not been run on Windows yet.
- On the real Kenya export above, 0.4.1 gives the same isolates, genes and lab results as 0.3.0 (equal checksums), and all 3,256 result tables compared are identical.
- The gene-to-family map is simplified. For clinical or policy use, check genes against the NCBI Reference Gene Catalog.
- The data file is not in this repository: put your download in `data\inbox\`.
- The automatic checks skip one known issue in Pillow (CVE-2026-137940), which has no fixed release yet. Streamlit brings Pillow in, and this project never opens images.
