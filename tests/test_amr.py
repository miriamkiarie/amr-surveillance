import math

import pytest
from conftest import age, browser_csv

from amr import formats, marts
from amr.genes import gene_class
from amr.stats import wilson

ROWS = [
    '"E.coli and Shigella","s1","PDT1","Kenya: Nairobi","2019-05-01","SAMN1",'
    '"blaCTX-M-15=COMPLETE,sul2=COMPLETE","ceftriaxone=R,ciprofloxacin=S","clinical"',
    '"E.coli and Shigella","s2","PDT2","Kenya","2019","SAMN2","sul2=COMPLETE","ceftriaxone=S","clinical"',
    '"E.coli and Shigella","s3","PDT3","Kenya: Kisumu","2020-01","SAMN3","blaCTX-M-27=COMPLETE",'
    '"ceftriaxone=R,meropenem=ND","clinical"',
    '"E.coli and Shigella","s4","PDT4","China","2020","SAMN4","","","environmental"',
    '"Klebsiella pneumoniae","s5","PDT5","missing","missing","SAMN5","blaKPC-2=COMPLETE","","clinical"',
]


def test_wilson_by_hand():
    p, lo, hi = wilson(8, 10)
    assert p == 0.8 and lo == pytest.approx(0.4902, abs=1e-4) and hi == pytest.approx(0.9433, abs=1e-4)
    assert math.isnan(wilson(0, 0)[0])
    assert wilson(0, 5)[1] == 0.0


def test_parsers():
    assert formats.year_of("2019-05-01") == 2019 and formats.year_of("missing") is None
    assert formats.country_of("Kenya: Nairobi") == "Kenya" and formats.country_of("not collected") is None
    assert formats.split_pairs("a=COMPLETE,b=PARTIAL") == [("a", "COMPLETE"), ("b", "PARTIAL")]
    assert formats.split_pairs("") == []


def test_gene_classes():
    assert gene_class("blaCTX-M-15") == "ESBL (CTX-M)"
    assert gene_class("blaKPC-2") == "Carbapenemase"
    assert gene_class("blaTEM-1") == "Other beta-lactamase"
    assert gene_class("aac(6')-Ib-cr5") == "Fluoroquinolone"
    assert gene_class("aac(3)-IIa") == "Aminoglycoside"
    assert gene_class("gyrA_S83L") == "Fluoroquinolone"


def test_browser_export_loads_and_explodes_to_one_row_per_gene_and_drug(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/kenya.csv", ROWS)
    [r] = ing.run_once()
    assert r.status == "accepted" and r.rows == 5
    assert con.execute("SELECT count(*) FROM fact_gene").fetchone()[0] == 5
    # meropenem=ND means not tested, so it is dropped
    assert con.execute("SELECT count(*) FROM fact_ast").fetchone()[0] == 4
    k = con.execute("SELECT country, collection_year FROM dim_isolate WHERE isolate_id='PDT5'").fetchone()
    assert k == (None, None)


def test_tsv_ftp_layout_is_recognised(env):
    root, con, ing = env
    p = root / "data/inbox/ftp.tsv"
    p.write_text(
        "target_acc\ttaxgroup_name\tgeo_loc_name\tcollection_date\tAMR_genotypes\tAST_phenotypes\n"
        "PDT9\tSalmonella enterica\tKenya\t2021\tqnrS1=COMPLETE\tNULL\n",
        encoding="utf-8",
    )
    age(p)
    [r] = ing.run_once()
    assert r.status == "accepted"
    assert con.execute("SELECT gene_class FROM fact_gene").fetchone()[0] == "Fluoroquinolone"


def test_newer_snapshot_replaces_an_isolate_and_counts_changes(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", ROWS[:2])
    ing.run_once()
    changed = ROWS[1].replace('"2019","SAMN2"', '"2018","SAMN2"')
    browser_csv(root / "data/inbox/b.csv", [changed, ROWS[2]])
    ing.run_once()
    assert con.execute("SELECT count(*) FROM dim_isolate").fetchone()[0] == 3
    assert con.execute("SELECT collection_year FROM dim_isolate WHERE isolate_id='PDT2'").fetchone()[0] == 2018
    new, ch = con.execute(
        "SELECT new_isolates, changed_isolates FROM ops_snapshot ORDER BY loaded_at DESC LIMIT 1"
    ).fetchone()
    assert (new, ch) == (1, 1)


def test_duplicate_isolates_in_one_file_are_quarantined(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/d.csv", [ROWS[0], ROWS[0]])
    [r] = ing.run_once()
    assert r.status == "quarantined" and "more than once" in r.reason


def test_non_ncbi_file_is_quarantined(env):
    root, con, ing = env
    p = root / "data/inbox/other.csv"
    p.write_text("a,b\n1,2\n", encoding="utf-8")
    age(p)
    assert ing.run_once()[0].status == "quarantined"


def test_marts_counts_and_ranges(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/k.csv", ROWS)
    ing.run_once()
    g = marts.gene_prevalence(con, "E.coli and Shigella", "Kenya", "ESBL (CTX-M)")
    assert g[["year", "n", "x"]].values.tolist() == [[2019, 2, 1], [2020, 1, 1]]
    assert g.small_n.all()
    r = marts.resistance_by_year(con, "E.coli and Shigella", "Kenya", "ceftriaxone")
    assert r[["year", "n", "x"]].values.tolist() == [[2019, 2, 1], [2020, 1, 1]]
    c = marts.concordance(con).set_index("drug")
    # ceftriaxone: R with CTX-M (PDT1, PDT3) -> sens 2/2; S without (PDT2) -> spec 1/1
    assert c.loc["ceftriaxone", "sensitivity"] == 1.0 and c.loc["ceftriaxone", "specificity"] == 1.0


def test_placeholder_and_future_years_are_unknown():
    from amr.formats import year_of

    assert year_of("1905") is None and year_of("2999-01-01") is None
    assert year_of("2019-05-02") == 2019 and year_of("missing") is None


def test_headline_skips_small_recent_years():
    import pandas as pd

    from amr.marts import headline_row

    g = pd.DataFrame({"year": [2022, 2023, 2024], "n": [91, 85, 1], "small_n": [False, False, True]})
    assert headline_row(g).year == 2023
    assert headline_row(g[g.year == 2024]).year == 2024  # nothing big enough: newest, caller warns
