"""Validate the whole group before running any of its targets."""

import os
import re
from pathlib import Path


def plan(directories: str) -> list[str]:
    targets = directories.split()
    if not 1 <= len(targets) <= 10 or len(set(targets)) != len(targets):
        raise ValueError("Expected 1 to 10 distinct city targets")
    for target in targets:
        path = Path(target)
        if (not re.fullmatch(r"(?:cities|prefectures)/[a-z][a-z0-9_]{1,62}", target)
                or not path.is_dir() or path.resolve() != Path.cwd() / path):
            raise ValueError("Invalid city target")
    return targets


if __name__ == "__main__":
    for index, target in enumerate(plan(os.environ["DIRECTORIES"]), 1):
        print(f"target{index}={target}")
