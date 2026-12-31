"""NCBI Pathogen Detection exports: the Isolates Browser download (CSV or TSV) and the FTP metadata TSV.

`read_table` does the file reading. `parse` is pure: a table of text in, clean tables out, no files and no database.
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from .config import Limits
from .genes import gene_class

log = logging.getLogger(__name__)


class RejectFile(Exception):
    """The file breaks a rule. The message is the reason shown to people."""


ALIASES = {
    "isolate_accession": ["isolate", "target_acc"],
    "biosample": ["biosample", "biosample_acc"],
    "organism_group": ["organism_group", "taxgroup_name"],
    "scientific_name": ["scientific_name"],
    "collection_date": ["collection_date"],
    "location": ["location", "geo_loc_name"],
    "isolation_source": ["isolation_source"],
    "host": ["host"],
    "isolation_type": ["isolation_type", "epi_type"],
    "amr_genotypes": ["amr_genotypes"],
    "ast_phenotypes": ["ast_phenotypes"],
}
# An incoming isolate replaces its old record completely, so a file without one of these would erase good data.
REQUIRED = ("isolate_accession", "organism_group", "collection_date", "location", "amr_genotypes", "ast_phenotypes")
AST_MAP = {
    "S": "S",
    "R": "R",
    "I": "I",
    "SDD": "I",
    "NS": "R",
    "RESISTANT": "R",
    "SUSCEPTIBLE": "S",
    "INTERMEDIATE": "I",
}
AST_NOT_TESTED = {"ND", "NA", "NOT DETERMINED", ""}
MISSING = {"", "missing", "not collected", "not provided", "not applicable", "unknown", "na", "nan", "none", "null"}
EARLIEST_PLAUSIBLE_YEAR = 1950  # NCBI has placeholder dates such as 1905; treat those as unknown


@dataclass
class Parsed:
    """One file, cleaned. rows_in = len(isolates) + rows_without_id + older_versions."""

    isolates: pd.DataFrame
    genes: pd.DataFrame
    ast: pd.DataFrame
    rows_in: int
    rows_without_id: int
    older_versions: int
    unreadable_dates: int
    unknown_ast_codes: Counter
    ast_conflicts: int


# ---- reading ---------------------------------------------------------------------------------------
def norm(col: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", col.strip().lstrip("#").lower()).strip("_")


def read_header(path: Path, n_bytes: int = 65536) -> str:
    """First line of a text file, lower-cased, BOM removed."""
    with path.open("rb") as f:
        raw = f.read(n_bytes)
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    return text.splitlines()[0].strip().lower() if text else ""


def _sep(head: str) -> str:
    return "\t" if head.count("\t") > head.count(",") else ","


def matches(path: Path) -> bool:
    head = read_header(path)
    cols = {norm(c) for c in head.split(_sep(head))}
    has_id = bool(cols & {"isolate", "target_acc", "biosample", "biosample_acc"})
    has_org = bool(cols & {"organism_group", "taxgroup_name", "scientific_name", "amr_genotypes"})
    return has_id and has_org


def _check_shape(path: Path, sep: str) -> None:
    """Every line must be one row with as many cells as the header. pandas pads short rows without saying so."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter=sep)
        width = len(next(reader, []))
        for row in reader:
            if row and len(row) != width:
                raise RejectFile(f"line {reader.line_num} has {len(row)} cells but the header has {width}")


def read_table(path: Path) -> pd.DataFrame:
    """Read every cell as text. Refuses a file whose lines do not each become exactly one full row."""
    sep = _sep(read_header(path))
    try:
        _check_shape(path, sep)
        raw = pd.read_csv(path, sep=sep, dtype=str, keep_default_na=False, encoding="utf-8-sig", index_col=False)
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError, csv.Error) as e:
        raise RejectFile(f"could not read the table: {type(e).__name__}: {e}") from e
    with path.open("rb") as f:
        lines = sum(1 for line in f if line.strip()) - 1
    if lines != len(raw):
        raise RejectFile(f"{lines} data lines became {len(raw)} rows: a quote is probably left open in the file")
    return raw


# ---- cell rules ------------------------------------------------------------------------------------
def _clean(v) -> str | None:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()
    return None if s.lower() in MISSING else s


def year_of(v) -> int | None:
    s = _clean(v)
    m = re.match(r"^(19|20)\d{2}", s or "")
    if not m:
        return None
    y = int(m.group(0))
    return y if EARLIEST_PLAUSIBLE_YEAR <= y <= datetime.now(UTC).year else None


def date_is_unreadable(v) -> bool:
    """True for a filled-in date that does not start with a year. 01/05/2019 may be May or January: never guess."""
    s = _clean(v)
    return s is not None and not re.match(r"^\d{4}(?!\d)|^\d{8}$", s)


def country_of(v) -> str | None:
    s = _clean(v)
    c = s.split(":")[0].strip() if s else None
    if c and (c.islower() or (c.isupper() and len(c) > 3)):  # kenya, KENYA; leaves USA and UK alone
        c = c.title()
    return c or None


def split_accession(s: str) -> tuple[str, int | None]:
    """'PDT000031325.2' -> ('PDT000031325', 2). NCBI raises the number when an isolate is re-assembled."""
    m = re.match(r"^(PDT\d+)\.(\d+)$", s)
    return (m.group(1), int(m.group(2))) if m else (s, None)


def split_pairs(v) -> list[tuple[str, str]]:
    """'blaCTX-M-15=COMPLETE,sul2=COMPLETE' -> [('blaCTX-M-15','COMPLETE'), ('sul2','COMPLETE')]."""
    s = _clean(v)
    if not s:
        return []
    out = []
    for part in s.split(","):
        part = part.strip().strip('"')
        if not part:
            continue
        name, _, val = part.rpartition("=") if "=" in part else (part, "", "")
        out.append((name.strip(), val.strip()))
    return out


# ---- the transformation ----------------------------------------------------------------------------
def _pick_columns(raw: pd.DataFrame) -> pd.DataFrame:
    raw = raw.rename(columns=norm)
    if raw.columns.duplicated().any():
        raise RejectFile(f"columns appear twice: {sorted(set(raw.columns[raw.columns.duplicated()]))}")
    found = {canon: next((n for n in names if n in raw.columns), None) for canon, names in ALIASES.items()}
    absent = [" or ".join(ALIASES[c]) for c in REQUIRED if found[c] is None]
    if absent:
        raise RejectFile(f"columns missing: {', '.join(absent)}. Turn them on in the Isolates Browser and export again")
    return pd.DataFrame({canon: raw[n] if n else None for canon, n in found.items()}, index=raw.index)


def _check_share(bad: int, total: int, limit: float, what: str) -> None:
    if total and bad / total > limit:
        raise RejectFile(f"{bad} of {total} {what}, over the limit of {limit:.0%}")


def parse(raw: pd.DataFrame, limits: Limits | None = None) -> Parsed:
    limits = limits or Limits()
    if raw.empty:
        raise RejectFile("the file has a header but no rows")
    df = _pick_columns(raw)
    rows_in = len(df)

    df["isolate_accession"] = df["isolate_accession"].map(_clean)
    without_id = int(df["isolate_accession"].isna().sum())
    _check_share(without_id, rows_in, limits.max_blank_id_share, "rows have no isolate accession")
    df = df[df["isolate_accession"].notna()].copy()
    if df["isolate_accession"].duplicated().any():
        n = int(df["isolate_accession"].duplicated().sum())
        raise RejectFile(f"{n} isolate identifiers appear more than once in the file")
    pairs = df["isolate_accession"].map(split_accession)
    df["isolate_id"] = pairs.str[0]
    df["isolate_version"] = pairs.str[1].astype("Int64")
    newest = df["isolate_version"].fillna(0).groupby(df["isolate_id"]).transform("max")
    is_newest = df["isolate_version"].fillna(0) == newest
    older_versions = int((~is_newest).sum())
    df = df[is_newest]

    if df["organism_group"].map(_clean).isna().all():
        raise RejectFile("no row has an organism group")
    filled = int(df["collection_date"].map(_clean).notna().sum())
    unreadable = int(df["collection_date"].map(date_is_unreadable).sum())
    _check_share(unreadable, filled, limits.max_unreadable_date_share, "dates do not start with a year")

    genes, asts, unknown, tested, conflicts, hashes = [], [], Counter(), 0, 0, []
    for iso, g, a in zip(df.isolate_id, df.amr_genotypes, df.ast_phenotypes, strict=True):
        seen_genes: dict[str, str | None] = {}
        for name, call in split_pairs(g):
            seen_genes.setdefault(name, call or None)  # the first call listed for a gene is kept
        seen_drugs: dict[str, set] = {}
        for drug, val in split_pairs(a):
            code = val.upper()
            if code in AST_NOT_TESTED:
                continue
            tested += 1
            if code not in AST_MAP:
                unknown[val] += 1
                continue
            seen_drugs.setdefault(drug.lower(), {})[AST_MAP[code]] = val
        rows = [(iso, name, call, gene_class(name)) for name, call in seen_genes.items()]
        genes.extend(rows)
        for drug, results in seen_drugs.items():
            if len(results) > 1:  # R and S for one drug: neither can be trusted, so neither is stored
                conflicts += 1
                log.warning("lab_conflict isolate=%s drug=%s results=%s", iso, drug, "/".join(sorted(results)))
                continue
            [(result, val)] = results.items()
            asts.append((iso, drug, result, val))
        # the family is part of the hash, so a corrected gene map rewrites the isolates it affects
        hashes.append(repr((sorted(map(repr, rows)), sorted((d, sorted(r)) for d, r in seen_drugs.items()))))
    if unknown:
        log.warning("unknown_lab_codes %s", dict(unknown))
    _check_share(sum(unknown.values()), tested, limits.max_unknown_ast_share, f"lab codes are unknown {dict(unknown)}")
    gene_df = pd.DataFrame(genes, columns=["isolate_id", "gene", "call", "gene_class"], dtype=object)
    ast_df = pd.DataFrame(asts, columns=["isolate_id", "drug", "result", "raw"], dtype=object)

    iso_df = pd.DataFrame(
        {
            "isolate_id": df.isolate_id,
            "isolate_version": df.isolate_version,
            "biosample": df.biosample.map(_clean),
            "organism_group": df.organism_group.map(_clean),
            "scientific_name": df.scientific_name.map(_clean),
            "country": df.location.map(country_of),
            "location": df.location.map(_clean),
            "collection_year": df.collection_date.map(year_of).astype("Int64"),
            "isolation_source": df.isolation_source.map(_clean),
            "host": df.host.map(_clean),
            "isolation_type": df.isolation_type.map(_clean),
            "has_genotype": df.isolate_id.isin(set(gene_df.isolate_id)),
            "has_ast": df.isolate_id.isin(set(ast_df.isolate_id)),
        }
    )
    iso_df["record_hash"] = [
        hashlib.sha256(repr((row, h)).encode()).hexdigest()
        for row, h in zip(iso_df.astype(str).itertuples(index=False, name=None), hashes, strict=True)
    ]
    return Parsed(iso_df, gene_df, ast_df, rows_in, without_id, older_versions, unreadable, unknown, conflicts)
