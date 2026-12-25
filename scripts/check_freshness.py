"""Tell which datasets have not been published for longer than their update interval.

README.md「公開が止まったとき」. A failed Apply is reported by the workflow that ran it,
but a job that never started, a schedule that stopped and a build that is run by hand
report nothing. This reads what was actually published: the date of the version each
dataset's main points to on data.queria.io.

freshness.txt lists `<dataset> <days>` per line (# starts a comment). A dataset is late
when its latest version is more than <days> days old. It is reported on the first day it
is late and every 7 days after that, so one stop makes one message a week, not one a day.

FRESHNESS_EXTRA adds datasets in the same form, for the ones that are not listed in
the file (one per line, or `;` between them).

A dataset that cannot be read (a private one without QUERIA_API_KEY, a wrong name) is
printed and not reported.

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


def get(url: str) -> bytes:
    key = os.environ.get("QUERIA_API_KEY")
    headers = {"User-Agent": "dataset-shared", **({"Authorization": f"Bearer {key}"} if key else {})}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return response.read()


def published_at(name: str) -> datetime.datetime | None:
    """When the version main points to was made. None when the dataset cannot be read."""
    try:
        version = get(f"{ROOT}/{name}/refs/heads/main").decode().strip()
        made = json.loads(get(f"{ROOT}/{name}/versions/{version}/version.json"))["created_at"]
    except (urllib.error.URLError, KeyError, ValueError):
        return None
    return datetime.datetime.fromisoformat(made.replace("Z", "+00:00"))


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
    for name in sorted(name for name, made in dates.items() if made is None):
        print(f"{name}: cannot be read")
    ages = {name: (now - made).days for name, made in dates.items() if made}
    for name, age in sorted(ages.items()):
        print(f"{name}: {age} days (limit {limit[name]})")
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
