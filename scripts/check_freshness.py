"""Tell which datasets have not been published for longer than their update interval.

README.md「公開が止まったとき」. A failed Apply is reported by the workflow that ran it,
but a job that never started, a schedule that stopped and a build that is run by hand
report nothing. This reads what was actually published: the date of the latest version of
each dataset on data.queria.io, in FDL v1 or v2.

freshness.txt lists `<dataset> <days>` per line (# starts a comment). A dataset is late
when its latest version is more than <days> days old. It is reported on the first day it
is late and every 7 days after that, so one stop makes one message a week, not one a day.

FRESHNESS_EXTRA adds datasets in the same form, for the ones that are not listed in
the file (one per line, or `;` between them).

A dataset that cannot be read (a private one without QUERIA_API_KEY, a wrong name) is
printed with the reason and not reported. When no dataset can be read the check fails.

Usage: python check_freshness.py [freshness.txt]
DISCORD_WEBHOOK_URL receives the message. Without it the late datasets are printed and
the exit code is 1.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = "https://data.queria.io/datasets/queria"
REMIND_EVERY = 7


def limits(text: str) -> dict[str, int]:
    """freshness.txt as {dataset: days}."""
    rows = (line.split("#")[0].split() for line in text.splitlines())
    return {name: int(days) for name, days in (row for row in rows if row)}


def get(url: str, key: str | None) -> bytes:
    headers = {"User-Agent": "dataset-shared", **({"Authorization": f"Bearer {key}"} if key else {})}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return response.read()


def moment(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def v1(name: str, key: str | None) -> datetime.datetime:
    version = get(f"{ROOT}/{name}/refs/heads/main", key).decode().strip()
    return moment(json.loads(get(f"{ROOT}/{name}/versions/{version}/version.json", key))["created_at"])


def v2(name: str, key: str | None) -> datetime.datetime:
    versions = json.loads(get(f"{ROOT}/{name}/datapackage.json", key))["resources"]
    # A withdrawn version may have no date.
    return max(moment(version.get("created") or version["fdl:published"]) for version in versions
               if not {"fdl:withdrawn", "fdl:expired", "fdl:expiring"} & version.keys())


def read(name: str, key: str | None) -> datetime.datetime:
    """The date of the latest version. A dataset is published as FDL v1, as v2 or as both,
    and the files of v1 stay after its last version there."""
    dates, errors = [], []
    for published in (v2, v1):
        try:
            dates.append(published(name, key))
        except (urllib.error.URLError, KeyError, ValueError) as error:
            errors.append(error)
    if not dates:
        raise errors[-1]
    return max(dates)


def published_at(name: str) -> datetime.datetime | str:
    """When the latest version was made, or why the dataset cannot be read.

    A public dataset is read without the key first: a key that is wrong or has expired
    must not hide every dataset.
    """
    why = ""
    for key in dict.fromkeys([None, os.environ.get("QUERIA_API_KEY") or None]):
        try:
            return read(name, key)
        except (urllib.error.URLError, KeyError, ValueError) as error:
            why = f"{'with' if key else 'without'} the key: {error}"
    return why


def late(ages: dict[str, int], limit: dict[str, int]) -> dict[str, int]:
    """The datasets to report today, as {dataset: days since the last version}."""
    return {
        name: age
        for name, age in sorted(ages.items())
        if age > limit[name] and (age - limit[name] - 1) % REMIND_EVERY == 0
    }


def message(found: dict[str, int], limit: dict[str, int]) -> str:
    lines = [f"- {name}: {age} days since the last version (expected within {limit[name]})" for name, age in found.items()]
    return "\n".join(["Datasets not published for longer than their update interval:", *lines])


def main(path: str) -> None:
    limit = limits(Path(path).read_text() + "\n" + os.environ.get("FRESHNESS_EXTRA", "").replace(";", "\n"))
    now = datetime.datetime.now(datetime.timezone.utc)
    dates = {name: published_at(name) for name in limit}
    for name, why in sorted((name, made) for name, made in dates.items() if isinstance(made, str)):
        print(f"{name}: cannot be read ({why})")
    ages = {name: (now - made).days for name, made in dates.items() if not isinstance(made, str)}
    for name, age in sorted(ages.items()):
        print(f"{name}: {age} days (limit {limit[name]})")
    if not ages:
        sys.exit("no dataset could be read, so nothing was checked")
    found = late(ages, limit)
    if not found:
        return
    text = message(found, limit)
    print(text)
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook:
        sys.exit(1)
    body = json.dumps({"embeds": [{"title": "Datasets Not Updated", "description": text, "color": 15105570}]}).encode()
    request = urllib.request.Request(
        webhook, data=body, headers={"Content-Type": "application/json", "User-Agent": "dataset-shared"}
    )
    urllib.request.urlopen(request, timeout=30).close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parents[1] / "freshness.txt"))
