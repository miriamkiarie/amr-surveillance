"""Analysis tables built from the warehouse. Each rate carries n and its Wilson 95% range."""

from __future__ import annotations

import duckdb
import pandas as pd

from .genes import DRUG_TO_CLASS
from .stats import wilson

SMALL_N = 30  # default; the dashboard passes small_n from configs/amr.yaml


def _with_range(df: pd.DataFrame, x: str, n: str, small_n: int) -> pd.DataFrame:
    r = [wilson(int(a), int(b)) for a, b in zip(df[x], df[n], strict=True)]
    df["share"], df["low"], df["high"] = zip(*r, strict=True) if r else ([], [], [])
    df["small_n"] = df[n] < small_n
    return df


def gene_prevalence(
    con: duckdb.DuckDBPyConnection,
    organism_group: str,
    country: str | None,
    gene_class: str,
    small_n: int = SMALL_N,
) -> pd.DataFrame:
    """Share of genotyped isolates carrying at least one gene of the class, per collection year."""
    df = con.execute(
        """SELECT i.collection_year AS year, count(*) AS n,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM fact_gene g WHERE g.isolate_id = i.isolate_id
                                                 AND g.gene_class = ?)) AS x
           FROM dim_isolate i
           WHERE i.has_genotype AND i.organism_group = ? AND (? IS NULL OR i.country = ?)
                 AND i.collection_year IS NOT NULL
           GROUP BY 1 ORDER BY 1""",
        [gene_class, organism_group, country, country],
    ).df()
    return _with_range(df, "x", "n", small_n)


def resistance_by_year(
    con: duckdb.DuckDBPyConnection,
    organism_group: str,
    country: str | None,
    drug: str,
    small_n: int = SMALL_N,
) -> pd.DataFrame:
    """Share of lab-tested isolates resistant (R) to one drug, per year. I counts as not resistant."""
    df = con.execute(
        """SELECT i.collection_year AS year, count(*) AS n, count(*) FILTER (WHERE a.result = 'R') AS x
           FROM fact_ast a JOIN dim_isolate i USING (isolate_id)
           WHERE a.drug = ? AND i.organism_group = ? AND (? IS NULL OR i.country = ?)
                 AND i.collection_year IS NOT NULL
           GROUP BY 1 ORDER BY 1""",
        [drug, organism_group, country, country],
    ).df()
    return _with_range(df, "x", "n", small_n)


def concordance(con: duckdb.DuckDBPyConnection, organism_group: str | None = None) -> pd.DataFrame:
    """Does carrying the gene class predict the lab result? Sensitivity = genes found among lab-resistant;
    specificity = no genes among lab-susceptible."""
    rows = []
    for drug, classes in DRUG_TO_CLASS.items():
        d = con.execute(
            """SELECT a.result = 'R' AS lab_r,
                      EXISTS (SELECT 1 FROM fact_gene g WHERE g.isolate_id = a.isolate_id
                              AND list_contains(?, g.gene_class)) AS gene
               FROM fact_ast a JOIN dim_isolate i USING (isolate_id)
               WHERE a.drug = ? AND i.has_genotype AND (? IS NULL OR i.organism_group = ?)""",
            [list(classes), drug, organism_group, organism_group],
        ).df()
        if d.empty:
            continue
        tp = int((d.lab_r & d.gene).sum())
        fn = int((d.lab_r & ~d.gene).sum())
        tn = int((~d.lab_r & ~d.gene).sum())
        fp = int((~d.lab_r & d.gene).sum())
        se = wilson(tp, tp + fn)
        sp = wilson(tn, tn + fp)
        rows.append(
            {
                "drug": drug,
                "gene classes": ", ".join(classes),
                "tested": len(d),
                "lab resistant": tp + fn,
                "sensitivity": se[0],
                "sens low": se[1],
                "sens high": se[2],
                "specificity": sp[0],
                "spec low": sp[1],
                "spec high": sp[2],
            }
        )
    return pd.DataFrame(rows)


def headline_row(g: pd.DataFrame) -> pd.Series:
    """The year a headline should quote: the latest year with enough isolates (small_n).

    Quoting the newest year blindly can mean quoting one isolate ("0 of 1"). If no year is big
    enough, fall back to the newest year and let the caller warn the reader.
    """
    big = g[~g.small_n]
    return (big if not big.empty else g).iloc[-1]
