"""AMR dashboard for a stewardship committee. Run:  streamlit run app/dashboard.py"""

from __future__ import annotations

import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from amr import config, marts, warehouse  # noqa: E402

BLUE, ORANGE = "#257de0", "#f47230"
st.set_page_config(page_title="AMR surveillance", layout="wide")
cfg = config.load()
db = config.ROOT / cfg["warehouse"]
if not db.exists():
    st.title("AMR surveillance")
    st.info(
        "No warehouse yet. Put an NCBI Pathogen Detection export in data/inbox, run "
        "`python scripts/ingest.py`, then reload this page."
    )
    st.stop()
SMALL_N = cfg["small_n"]
try:
    warehouse.connect(db, read_only=True).close()
except warehouse.SchemaError as e:
    st.error(str(e))
    st.stop()


def ask(fn, *args):
    """Open, read, close. A page that kept the file open would block the next ingest."""
    with warehouse.connect(db, read_only=True) as con:
        return fn(con, *args)


def q(sql: str, params: list | None = None) -> pd.DataFrame:
    return ask(lambda con: con.execute(sql, params or []).df())


def dot_whisker(df: pd.DataFrame, y_title: str) -> alt.Chart:
    d = df.assign(
        pct=100 * df.share,
        lo=100 * df.low,
        hi=100 * df.high,
        size_note=df.small_n.map({True: f"under {SMALL_N} isolates", False: "enough isolates"}),
    )
    base = alt.Chart(d).encode(x=alt.X("year:O", title="Collection year"))
    rule = base.mark_rule(color=BLUE, strokeWidth=2).encode(
        y=alt.Y("lo:Q", title=y_title, scale=alt.Scale(domain=[0, 100])), y2="hi:Q"
    )
    pts = base.mark_point(size=90, strokeWidth=2, color=BLUE).encode(
        y="pct:Q",
        fill=alt.condition("datum.small_n", alt.value("white"), alt.value(BLUE)),
        tooltip=[
            "year:O",
            alt.Tooltip("pct:Q", format=".0f", title="%"),
            alt.Tooltip("lo:Q", format=".0f"),
            alt.Tooltip("hi:Q", format=".0f"),
            "x:Q",
            "n:Q",
            "size_note:N",
        ],
    )
    return (rule + pts).properties(height=320)


st.title("Antimicrobial resistance: what the public isolate data shows")
groups = q(
    "SELECT organism_group, count(*) AS n FROM dim_isolate WHERE organism_group IS NOT NULL GROUP BY 1 ORDER BY n DESC"
)
if groups.empty:
    st.warning("The warehouse is empty. Ingest an NCBI export first.")
    st.stop()
c1, c2 = st.columns(2)
default_org = cfg["default_organism_group"]
org = c1.selectbox(
    "Organism group",
    groups.organism_group,
    index=int((groups.organism_group == default_org).idxmax()) if default_org in set(groups.organism_group) else 0,
)
countries = [
    "All countries",
    *q(
        "SELECT country, count(*) n FROM dim_isolate WHERE organism_group = ? AND "
        "country IS NOT NULL GROUP BY 1 ORDER BY n DESC",
        [org],
    ).country,
]
default_c = cfg["default_country"] if cfg["default_country"] in countries else "All countries"
country_pick = c2.selectbox("Country", countries, index=countries.index(default_c))
country = None if country_pick == "All countries" else country_pick
place = country or "all countries"

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    ["Summary for the committee", "Lab resistance", "Genes found", "Gene vs lab check", "Data health"]
)

with tab1:
    classes = q("SELECT DISTINCT gene_class FROM fact_gene ORDER BY 1").gene_class.tolist()
    gc = st.selectbox(
        "Resistance gene family",
        classes,
        index=classes.index(cfg["default_gene_class"]) if cfg["default_gene_class"] in classes else 0,
    )
    g = ask(marts.gene_prevalence, org, country, gc, SMALL_N)
    if g.empty:
        st.info("No genotyped isolates with a collection year for this choice.")
    else:
        last = marts.headline_row(g)
        st.markdown(
            f"**In {place}, about {round(10 * last.share)} in 10 {org} isolates collected in "
            f"{int(last.year)} carried a gene from the {gc} family ({int(last.x)} of {int(last.n)}; we are fairly sure "
            f"the true share among isolates like these is {100 * last.low:.0f}% to {100 * last.high:.0f}%).**"
            + (f" Caution: no year has {SMALL_N} or more isolates, so this is a small sample." if last.small_n
               else "")
        )
        st.altair_chart(dot_whisker(g, f"% of isolates carrying {gc}"), width="stretch")
        st.markdown(
            "**How to read it:** each dot is one year's share; the line through it is the range we are fairly "
            f"sure of. Hollow dots are years with fewer than {SMALL_N} isolates: do not read much into them.\n\n"
            "**What to do:** if a gene family linked to your first-line drug is common and rising, ask the lab to "
            "confirm with local test results and review the empirical treatment guideline.\n\n"
            "**What this does not prove:** public isolates over-represent severe, resistant and outbreak cases, "
            "because those are the ones labs choose to sequence. These shares are likely higher than in the "
            "community. A gene shows potential resistance; only a lab test shows it in practice."
        )

with tab2:
    drugs = q(
        "SELECT a.drug, count(*) n FROM fact_ast a JOIN dim_isolate i USING (isolate_id) "
        "WHERE i.organism_group = ? AND (? IS NULL OR i.country = ?) GROUP BY 1 ORDER BY n DESC",
        [org, country, country],
    )
    if drugs.empty:
        st.info(
            f"No lab (AST) results for {org} in {place}. Most public isolates have genes only. "
            "Try 'All countries', or download an export with the AST phenotypes column turned on."
        )
    else:
        drug = st.selectbox("Antibiotic", drugs.drug)
        r = ask(marts.resistance_by_year, org, country, drug, SMALL_N)
        st.altair_chart(dot_whisker(r, f"% resistant to {drug}"), width="stretch")
        st.caption("Resistant means the lab result was R (or non-susceptible). Intermediate counts as not resistant.")

with tab3:
    top = q(
        """SELECT g.gene, g.gene_class, count(DISTINCT g.isolate_id) AS isolates FROM fact_gene g
               JOIN dim_isolate i USING (isolate_id) WHERE i.organism_group = ? AND (? IS NULL OR i.country = ?)
               GROUP BY ALL ORDER BY isolates DESC LIMIT 20""",
        [org, country, country],
    )
    if not top.empty:
        st.altair_chart(
            alt.Chart(top)
            .mark_bar(color=BLUE)
            .encode(
                x=alt.X("isolates:Q", title="Isolates carrying the gene"),
                y=alt.Y("gene:N", sort="-x", title=None),
                tooltip=["gene", "gene_class", "isolates"],
            )
            .properties(height=420),
            width="stretch",
        )
        st.caption(
            "Gene families come from a simplified map in src/amr/genes.py. Check reported genes "
            "against the NCBI Reference Gene Catalog."
        )

with tab4:
    c = ask(marts.concordance, org)
    if c.empty:
        st.info("Needs isolates that have both genes and lab results.")
    else:
        st.markdown(
            "**Sensitivity**: of isolates the lab called resistant, the share where we found a matching "
            "gene. **Specificity**: of isolates the lab called susceptible, the share with no such gene."
        )
        st.dataframe(c.round(2), width="stretch", hide_index=True)

with tab5:
    st.dataframe(
        q(
            'SELECT received_at AS "received (UTC)", status, rows_loaded, file_name, reason '
            "FROM ops_file_ledger ORDER BY received_at DESC"
        ),
        width="stretch",
        hide_index=True,
    )
    st.dataframe(
        q(
            'SELECT loaded_at AS "loaded (UTC)", exported_at AS "exported (UTC)", rows_in, isolates, new_isolates, '
            "changed_isolates, rows_without_id, older_versions, unreadable_dates, unknown_ast_codes, ast_conflicts, "
            "missing_year, missing_country FROM ops_snapshot ORDER BY loaded_at DESC"
        ),
        width="stretch",
        hide_index=True,
    )
    st.dataframe(
        q(
            "SELECT organism_group, country, count(*) AS isolates, count(*) FILTER (WHERE has_genotype) "
            "AS with_genes, count(*) FILTER (WHERE has_ast) AS with_lab_results FROM dim_isolate "
            "GROUP BY ALL ORDER BY isolates DESC LIMIT 30"
        ),
        width="stretch",
        hide_index=True,
    )
