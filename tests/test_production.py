"""Each test is a way real files or real runs go wrong. All data here is made up."""

import os
import shutil
import subprocess
import sys

import duckdb
import pandas as pd
import pytest
from conftest import BROWSER_HEADER, age, browser_csv

from amr import formats, ingest_core, warehouse
from amr.config import Limits

COLS = ["Isolate", "Organism group", "Location", "Collection date", "BioSample", "AMR genotypes", "AST phenotypes"]


def table(*rows, cols=COLS):
    return pd.DataFrame([list(r) for r in rows], columns=cols, dtype=str)


def iso(n, version=1, date="2019", genes="sul2=COMPLETE", ast="", country="Kenya", org="E.coli and Shigella"):
    return f'"{org}","s{n}","PDT{n}.{version}","{country}","{date}","SAMN{n}","{genes}","{ast}","clinical"'


def count(con, table_name="dim_isolate"):
    return con.execute(f"SELECT count(*) FROM {table_name}").fetchone()[0]  # noqa: S608


# ---- parse: no files, no database ------------------------------------------------------------------
def test_empty_table_is_refused():
    with pytest.raises(formats.RejectFile, match="no rows"):
        formats.parse(table())


@pytest.mark.parametrize("gone", ["Collection date", "AMR genotypes", "AST phenotypes", "Location", "Isolate"])
def test_missing_column_is_named(gone):
    with pytest.raises(formats.RejectFile, match="columns missing"):
        formats.parse(table(("PDT1.1", "E", "Kenya", "2019", "S1", "", "")).drop(columns=gone))


def test_highest_version_wins_inside_one_file():
    p = formats.parse(
        table(("PDT1.2", "E", "Kenya", "2020", "S1", "", ""), ("PDT1.10", "E", "Kenya", "2021", "S1", "", ""))
    )
    assert p.isolates[["isolate_id", "isolate_version"]].values.tolist() == [["PDT1", 10]]
    assert p.older_versions == 1


def test_blank_ids_are_counted_then_refused_above_the_limit():
    rows = [(f"PDT{n}.1", "E", "Kenya", "2019", f"S{n}", "", "") for n in range(199)]
    p = formats.parse(table(*rows, ("", "E", "Kenya", "2019", "Sx", "", "")))
    assert (p.rows_in, p.rows_without_id, len(p.isolates)) == (200, 1, 199)
    with pytest.raises(formats.RejectFile, match="no isolate accession"):
        formats.parse(table(rows[0], ("", "E", "Kenya", "2019", "Sx", "", "")))


def test_excel_dates_are_refused_not_guessed():
    with pytest.raises(formats.RejectFile, match="do not start with a year"):
        formats.parse(table(("PDT1.1", "E", "Kenya", "01/05/2019", "S1", "", "")))
    assert not any(map(formats.date_is_unreadable, ["2019", "2019-05", "2015/2016", "1905-07-13", "missing", ""]))


def test_conflicting_lab_results_are_dropped_and_counted_in_either_order():
    for ast in ("ceftriaxone=S,ceftriaxone=R", "ceftriaxone=R,ceftriaxone=S"):
        p = formats.parse(table(("PDT1.1", "E", "Kenya", "2019", "S1", "", ast)))
        assert p.ast.empty and p.ast_conflicts == 1


def test_unknown_lab_codes_are_named():
    with pytest.raises(formats.RejectFile, match="RR"):
        formats.parse(table(("PDT1.1", "E", "Kenya", "2019", "S1", "", "ceftriaxone=RR")))


def test_null_text_is_missing_and_country_case_is_merged():
    p = formats.parse(
        table(("PDT1.1", "E", "NULL", "NULL", "NULL", "NULL", "NULL"), ("PDT2.1", "E", "kenya", "2019", "S", "", ""))
    )
    assert p.genes.empty and p.isolates.country.tolist()[1] == "Kenya" and pd.isna(p.isolates.country.iloc[0])
    assert formats.country_of("USA: Texas") == "USA" and formats.country_of("KENYA") == "Kenya"


# ---- reading ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "body,why",
    [
        ('PDT1.1\tE\t"open\t2019\t\t\nPDT2.1\tE\tKenya\t2019\t\t\nPDT3.1\tE\tKe"\t2019\t\t\n', "quote"),
        ("PDT1.1\tE\tKenya\t2019\t\t\nPDT2.1\tE\n", "has 2 cells"),
        ("PDT1.1\tE\tKenya\t2019\t\t\tx\n", "cells but the header"),
        ("PDT1.1\tE\tKenya\t2019\t\t\nPDT2.1\tE\tKenya\t2019\t\t\tx\ty\n", "cells but the header"),
    ],
)
def test_malformed_rows_are_refused(tmp_path, body, why):
    p = tmp_path / "x.tsv"
    header = "target_acc\ttaxgroup_name\tgeo_loc_name\tcollection_date\tAMR_genotypes\tAST_phenotypes\n"
    p.write_text(header + body, encoding="utf-8")
    with pytest.raises(formats.RejectFile, match=why):
        formats.read_table(p)


# ---- loading ---------------------------------------------------------------------------------------
def test_reassembled_isolate_replaces_the_old_version(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1), iso(2)], 120)
    browser_csv(root / "data/inbox/b.csv", [iso(1, version=2, genes="tet(A)=COMPLETE"), iso(2)], 60)
    assert [r.status for r in ing.run_once()] == ["accepted", "accepted"]
    assert count(con) == 2
    assert con.execute("SELECT gene FROM fact_gene WHERE isolate_id = 'PDT1'").fetchall() == [("tet(A)",)]
    # a change in genes alone is now counted as a change
    assert con.execute("SELECT changed_isolates FROM ops_snapshot ORDER BY loaded_at DESC LIMIT 1").fetchone() == (1,)


def test_files_load_oldest_first_whatever_their_names(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/a_new.csv", [iso(1, date="2021")], 60)
    browser_csv(root / "data/inbox/z_old.csv", [iso(1, date="2018")], 600)
    ing.run_once()
    assert con.execute("SELECT collection_year FROM dim_isolate").fetchone()[0] == 2021


def test_late_older_file_is_held_then_can_be_approved(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/new.csv", [iso(1, date="2021")], 60)
    ing.run_once()
    browser_csv(root / "data/inbox/old.csv", [iso(1, date="2018")], 600)
    [r] = ing.run_once()
    assert r.status == "held" and con.execute("SELECT collection_year FROM dim_isolate").fetchone()[0] == 2021
    ing.reload(root / "data/quarantine/old.csv", "mk", "the old file is right")
    assert con.execute("SELECT collection_year FROM dim_isolate").fetchone()[0] == 2018
    assert con.execute("SELECT approved_by FROM ops_reload").fetchall() == [("mk",)]
    assert not list((root / "data/quarantine").iterdir())


def test_short_file_is_held_but_a_different_search_is_not(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(n) for n in range(100)], 120)
    ing.run_once()
    browser_csv(root / "data/inbox/cut.csv", [iso(n) for n in range(40)], 60)
    browser_csv(root / "data/inbox/other.csv", [iso(n, org="Vibrio cholerae") for n in range(500, 510)], 50)
    assert [r.status for r in ing.run_once()] == ["held", "accepted"]
    assert count(con) == 110


@pytest.mark.parametrize("blank", [{"genes": ""}, {"date": ""}, {"ast": ""}, {"country": "missing"}])
def test_a_column_that_is_present_but_blank_cannot_erase_data(env, blank):
    root, con, ing = env
    full = {"ast": "ceftriaxone=R"}
    browser_csv(root / "data/inbox/a.csv", [iso(n, **full) for n in range(10)], 120)
    ing.run_once()
    browser_csv(root / "data/inbox/b.csv", [iso(n, **(full | blank)) for n in range(10)], 60)
    [r] = ing.run_once()
    assert r.status == "held" and "from 10 to 0" in r.reason
    assert count(con, "fact_gene") == 10 and count(con, "fact_ast") == 10


def test_earlier_accepted_file_can_be_reloaded(env):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1, date="2019")], 120)
    browser_csv(root / "data/inbox/b.csv", [iso(1, date="2020")], 60)
    ing.run_once()
    [a] = (root / "data/accepted").glob("*_a.csv")
    ing.reload(a, "mk", "b was wrong")
    assert con.execute("SELECT collection_year FROM dim_isolate").fetchone()[0] == 2019 and a.exists()
    with pytest.raises(ValueError):
        ing.reload(a, "", "")


def test_rerun_changes_nothing(env):
    root, con, ing = env
    p = browser_csv(root / "a.csv", [iso(1, ast="ceftriaxone=R"), iso(2)])
    for _ in range(3):
        shutil.copy2(p, root / "data/inbox/a.csv")
        ing.run_once()
    assert (count(con), count(con, "fact_gene"), count(con, "fact_ast"), count(con, "ops_snapshot")) == (2, 2, 1, 1)


def test_unchanged_isolates_move_to_the_new_snapshot_and_a_new_gene_map_is_applied(env, monkeypatch):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1), iso(2)], 120)
    ing.run_once()
    browser_csv(root / "data/inbox/b.csv", [iso(1), iso(2), iso(3)], 60)
    ing.run_once()
    assert con.execute("SELECT count(DISTINCT snapshot_sha) FROM dim_isolate").fetchall() == [(1,)]
    new_changed = "SELECT new_isolates, changed_isolates FROM ops_snapshot ORDER BY loaded_at DESC LIMIT 1"
    assert con.execute(new_changed).fetchall() == [(1, 0)] and count(con, "fact_gene") == 3
    monkeypatch.setattr(formats, "gene_class", lambda s: "Renamed")
    browser_csv(root / "data/inbox/c.csv", [iso(1), iso(2), iso(3), iso(4)], 30)
    ing.run_once()
    assert con.execute("SELECT DISTINCT gene_class FROM fact_gene").fetchall() == [("Renamed",)]


def test_our_own_bug_stops_the_run_and_leaves_the_file(env, monkeypatch):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1)])
    monkeypatch.setattr(formats, "gene_class", lambda s: {}["oops"])
    with pytest.raises(KeyError):
        ing.run_once()
    assert (root / "data/inbox/a.csv").exists() and count(con) == 0


def test_failure_after_the_deletes_rolls_everything_back(env, monkeypatch):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1, date="2019")], 120)
    ing.run_once()
    browser_csv(root / "data/inbox/b.csv", [iso(1, date="2020")], 60)

    def disk_full(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ing, "_ledger", disk_full)
    with pytest.raises(OSError, match="No space"):
        ing.run_once()
    assert con.execute("SELECT collection_year FROM dim_isolate").fetchone()[0] == 2019
    assert count(con, "fact_gene") == 1 and count(con, "ops_snapshot") == 1


def test_file_locked_after_commit_is_filed_next_time(env, monkeypatch):
    root, con, ing = env
    browser_csv(root / "data/inbox/a.csv", [iso(1)], 120)
    browser_csv(root / "data/inbox/b.csv", [iso(2)], 60)
    real = shutil.move

    def locked(src, dst):
        if str(src).endswith("a.csv"):
            raise PermissionError(13, "being used by another process")
        return real(src, dst)

    monkeypatch.setattr(ingest_core.shutil, "move", locked)
    assert [r.status for r in ing.run_once()] == ["accepted", "accepted"]
    monkeypatch.setattr(ingest_core.shutil, "move", real)
    [r] = ing.run_once()
    assert r.status == "duplicate" and count(con) == 2
    assert len(list((root / "data/accepted").glob("*_a.csv"))) == 1  # in accepted/, not in duplicates/


def test_oversized_file_is_refused(env):
    root, con, ing = env
    ing.limits = Limits(max_file_mb=0)
    browser_csv(root / "data/inbox/a.csv", [iso(1)])
    [r] = ing.run_once()
    assert r.status == "quarantined" and "limit" in r.reason


# ---- the warehouse file ----------------------------------------------------------------------------
def test_second_writer_waits_then_fails_loudly(tmp_path):
    db = tmp_path / "w.duckdb"
    warehouse.connect(db).close()
    hold = "import duckdb,sys; c=duckdb.connect(sys.argv[1]); print('up',flush=True); sys.stdin.read()"
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", hold, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as other:
        other.stdout.readline()
        with pytest.raises(duckdb.IOException):
            warehouse.connect(db, wait_s=0.5)
        other.stdin.close()
    warehouse.connect(db, wait_s=5).close()


def test_warehouse_from_older_code_is_refused(tmp_path):
    db = tmp_path / "w.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE dim_isolate (isolate_id VARCHAR)")
    with pytest.raises(warehouse.SchemaError, match="Upgrading"):
        warehouse.connect(db)


def test_ingest_script_exit_codes(tmp_path):
    from amr.config import ROOT

    project = tmp_path / "p"
    ignore = shutil.ignore_patterns("data", ".venv", "__pycache__")
    shutil.copytree(ROOT, project, ignore=ignore)
    env = {k: v for k, v in os.environ.items() if k != "AMR_WAREHOUSE"}

    def run(*args):
        cmd = [sys.executable, "scripts/ingest.py", *args]
        return subprocess.run(cmd, cwd=project, env=env, capture_output=True, text=True)  # noqa: S603

    assert run().returncode == 0
    browser_csv(project / "data/inbox/good.csv", [iso(1)])
    good = run()
    assert good.returncode == 0 and "rows_in=1" in good.stderr
    bad = project / "data/inbox/bad.csv"
    bad.write_text(BROWSER_HEADER + "\n", encoding="utf-8")
    age(bad)
    assert run().returncode == 2
    assert "quarantined" in run("--status").stdout
