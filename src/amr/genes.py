"""Simplified map from AMR gene symbols to the drug class they usually affect.

This is a simplified map for learning and dashboards. The authoritative source is the NCBI
Reference Gene Catalog (columns 'class' and 'subclass'); check any gene before you report on it.
Order matters: the first matching rule wins.
"""

from __future__ import annotations

import re

RULES: list[tuple[str, str]] = [
    (r"^bla(KPC|NDM|VIM|IMP|OXA-48|OXA-181|OXA-232|OXA-244|GES-5)", "Carbapenemase"),
    (r"^blaCTX-M", "ESBL (CTX-M)"),
    (r"^bla", "Other beta-lactamase"),
    (r"^mcr-", "Colistin"),
    (r"^(qnr|aac\(6'\)-Ib-cr|oqx|gyrA_|parC_|parE_)", "Fluoroquinolone"),
    (r"^(aac|aad|aph|ant|armA|rmt|npmA)", "Aminoglycoside"),
    (r"^sul", "Sulfonamide"),
    (r"^dfr", "Trimethoprim"),
    (r"^tet", "Tetracycline"),
    (r"^(erm|mph|msr)", "Macrolide"),
    (r"^(cat|cml|floR)", "Phenicol"),
    (r"^fos", "Fosfomycin"),
    (r"^van", "Glycopeptide"),
    (r"^mec", "Methicillin (MRSA)"),
]
_COMPILED = [(re.compile(p), c) for p, c in RULES]

# Which lab drug results a gene class is expected to predict (for the gene-vs-lab check).
DRUG_TO_CLASS: dict[str, tuple[str, ...]] = {
    "ceftriaxone": ("ESBL (CTX-M)", "Carbapenemase"),
    "cefotaxime": ("ESBL (CTX-M)", "Carbapenemase"),
    "ceftazidime": ("ESBL (CTX-M)", "Carbapenemase"),
    "meropenem": ("Carbapenemase",),
    "imipenem": ("Carbapenemase",),
    "ertapenem": ("Carbapenemase",),
    "ciprofloxacin": ("Fluoroquinolone",),
    "colistin": ("Colistin",),
    "gentamicin": ("Aminoglycoside",),
    "tetracycline": ("Tetracycline",),
    "trimethoprim-sulfamethoxazole": ("Sulfonamide", "Trimethoprim"),
}


def gene_class(symbol: str) -> str:
    for rx, cls in _COMPILED:
        if rx.search(symbol):
            return cls
    return "Other"
