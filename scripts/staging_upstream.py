"""Replay two published e-Stat catalogs in a disposable staging checkout."""

from pathlib import Path

from staging_check import require

TARGETS = {
    "deflator": "deflator.price_index",
    "area_classification": "general.small_areas",
    "world_area_profile": "profile.indicators_by_small_area",
}
BEFORE = "01a2cedd-afc7-77d8-a39f-60c46a425089"
AFTER = "01a2cf76-2812-778c-8f15-d4d618f6e60b"


def prepare(root: Path, package: str, name: str):
    # Both builds use exactly the same checkout. Only the e-Stat input varies.
    project = root / "dbt_project.yml"
    text = project.read_text()
    for prefix in ("CREATE SCHEMA IF NOT EXISTS ", "CALL "):
        text = text.replace(prefix + package + ".", prefix + name + ".")
    project.write_text(text)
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
