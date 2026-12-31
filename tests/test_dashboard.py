from pathlib import Path

from conftest import browser_csv
from streamlit.testing.v1 import AppTest
from test_amr import ROWS

APP = str(Path(__file__).resolve().parents[1] / "app" / "dashboard.py")


def test_dashboard_renders(env, monkeypatch):
    root, con, ing = env
    browser_csv(root / "data/inbox/k.csv", ROWS)
    ing.run_once()
    con.close()
    monkeypatch.setenv("AMR_WAREHOUSE", str(root / "wh.duckdb"))
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert any("carried a gene from the ESBL (CTX-M) family" in m.value for m in at.markdown)


def test_dashboard_without_warehouse(tmp_path, monkeypatch):
    monkeypatch.setenv("AMR_WAREHOUSE", str(tmp_path / "none.duckdb"))
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception and "No warehouse yet" in at.info[0].value
