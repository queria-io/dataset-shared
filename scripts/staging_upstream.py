"""Replay two published e-Stat catalogs in a disposable staging checkout."""

import json
from pathlib import Path

from staging_check import require

TARGETS = {
    "gov_documents": "search.pages",
    "area_stats": "land_price.price_by_small_area_annual",
    "deflator": "deflator.price_index",
    "area_classification": "general.small_areas",
    "world_area_profile": "profile.indicators_by_small_area",
}
BEFORE = "01a2cedd-afc7-77d8-a39f-60c46a425089"
AFTER = "01a2cf76-2812-778c-8f15-d4d618f6e60b"


def catalog(root, phase):
    if "dependencies" in json.loads((root / "datapackage.json").read_bytes()):
        # Public FDL releases 1.10.2 and 1.11.0, not the legacy writer IDs.
        return ("01a2cf8f-d7d3-7494-9d8b-9bb0a203de43" if phase == "changed"
                else "01a2cadc-3a34-76e7-b44d-2f75cf00f948")
    return AFTER if phase == "changed" else BEFORE


def prepare(root: Path, package: str, name: str):
    # Both builds use exactly the same checkout. Only the e-Stat input varies.
    project = root / "dbt_project.yml"
    text = project.read_text()
    for prefix in ("CREATE SCHEMA IF NOT EXISTS ", "CALL "):
        text = text.replace(prefix + package + ".", prefix + name + ".")
    project.write_text(text)
    if "dependencies" in json.loads((root / "datapackage.json").read_bytes()):
        return
    if package == "world_area_profile":
        path = root / "main.py"
        old = 'f"{UPSTREAM}/{name}/metadata.db"'
        new = old + """ + ("?v=" + os.environ["FDL_STAGE_E_STAT"] if name == "e_stat" else "")"""
    else:
        path = root / "profiles.yml"
        old = "https://data.queria.io/datasets/queria/e_stat/metadata.db"
        if package == "deflator":
            old = "{{ env_var('E_STAT', 'ducklake:" + old + "') }}"
            new = "ducklake:https://data.queria.io/datasets/queria/e_stat/metadata.db"
        else:
            new = old
        new += "?v={{ env_var('FDL_STAGE_E_STAT') }}"
    require(path.read_text().count(old) == 1, "Unexpected e-Stat source")
    path.write_text(path.read_text().replace(old, new))
