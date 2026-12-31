"""Small made-up files in the two NCBI layouts, used only to check the code."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from amr import warehouse
from amr.ingest_core import Ingestor

BROWSER_HEADER = (
    '"#Organism group","Strain","Isolate","Location","Collection date","BioSample",'
    '"AMR genotypes","AST phenotypes","Isolation type"'
)


def age(p: Path, seconds: float = 60) -> Path:
    t = time.time() - seconds
    os.utime(p, (t, t))
    return p


def browser_csv(path: Path, rows: list[str], seconds: float = 60) -> Path:
    path.write_text("\n".join([BROWSER_HEADER, *rows]) + "\n", encoding="utf-8")
    return age(path, seconds)


@pytest.fixture
def env(tmp_path):
    con = warehouse.connect(tmp_path / "wh.duckdb")
    ing = Ingestor(tmp_path, con)
    return tmp_path, con, ing
