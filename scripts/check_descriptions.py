"""Check the titles and descriptions a dataset declares.

README.md「記述の規約」. The rules are those of
https://docs.queria.io/publish/writing-descriptions. check.yml runs it on a pull
request and prints what it finds; with --strict a finding fails the run.

Reads tabledoc.yml and every *.tabledoc.yml under the given directory, or datapackage.json,
*.fdl.yml and *.fdl.md when there is no tabledoc.yml.

- every title and description has a value for each required language (ja and en)
- the dataset description is at most 200 Japanese characters. A paragraph that
  starts with 出典 is not counted: it names the sources and carries, word for
  word, any credit or notice their terms of use require (README.md「記述の規約」).
  Such a statement stays in the description and is never shortened
- the first paragraph of a table description is at most 120 characters and the
  description has at most 3 bullets
- a column has a title; the title is at most 20 characters and has no parentheses
- a column description is at most 100 characters
- a description holds no SQL, no validation result and no row count
- sentences of a dataset or table description end in です・ます

Usage: python check_descriptions.py [directory] [--strict] [--languages ja,en]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import fdl_files
import yaml

LANGUAGES = ("ja", "en")
DATASET_MAX = 200
SUMMARY_MAX = 120
BULLETS_MAX = 3
COLUMN_TITLE_MAX = 20
COLUMN_MAX = 100

JAPANESE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
BULLET = re.compile(r"^\s*[-*] ", re.M)
SQL = re.compile(r"```|\bselect\b.+\bfrom\b", re.I | re.S)
VALIDATION = re.compile(r"不一致|と一致(する|します|しました)|検証済")
ROW_COUNT = re.compile(r"[（(][\d,]+\s?(行|件)[）)]")
POLITE = re.compile(r"(です|ます|ません|でした|ました|ください|でしょう)[）)」]*(（[^（）]*）)?$")
SOURCE = re.compile(r"^出典")
PARENTHESES = re.compile(r"[（(]")


def texts(value: object) -> dict[str, str]:
    """A title or description as {language: text}. A plain string is Japanese."""
    if isinstance(value, dict):
        return {k: str(v) for k, v in value.items() if v}
    return {"ja": str(value)} if value else {}


def missing_languages(value: object, languages: tuple[str, ...]) -> list[str]:
    found = texts(value)
    return [language for language in languages if language not in found] if found else []


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"。|\n", text) if s.strip() and not BULLET.match(s)]


def counted(text: str) -> str:
    """The description without its source paragraphs, which are not counted."""
    return "\n\n".join(p for p in re.split(r"\n\s*\n", text) if not SOURCE.match(p.strip()))


def body_problems(text: str) -> list[str]:
    return [
        message
        for pattern, message in (
            (SQL, "holds SQL: move it to a guide"),
            (VALIDATION, "holds a validation result: move it to a test"),
            (ROW_COUNT, "holds a row count: it changes with every build"),
        )
        if pattern.search(text)
    ]


def style_problems(text: str) -> list[str]:
    body = counted(text)
    plain = [s for s in sentences(body) if JAPANESE.search(s) and body.count(s + "。") and not POLITE.search(s)]
    return [f"sentence does not end in です・ます: {plain[0][-20:]}"] if plain else []


def language_problems(entry: dict, languages: tuple[str, ...]) -> list[str]:
    return [
        f"{key} has no {language}"
        for key in ("title", "description")
        for language in missing_languages(entry.get(key), languages)
    ]


def dataset_problems(doc: dict, languages: tuple[str, ...]) -> list[str]:
    ja = texts(doc.get("description")).get("ja", "")
    length = len(counted(ja))
    return [
        *([] if doc.get("title") else ["no title"]),
        *([] if ja else ["no description"]),
        *language_problems(doc, languages),
        *([f"description is {length} characters without the source paragraph (at most {DATASET_MAX})"] if length > DATASET_MAX else []),
        *body_problems(ja),
        *style_problems(ja),
    ]


def schema_problems(schema: dict, languages: tuple[str, ...]) -> list[str]:
    return [*([] if schema.get("title") else ["no title"]), *language_problems(schema, languages)]


def table_problems(doc: dict, languages: tuple[str, ...]) -> list[str]:
    ja = texts(doc.get("description")).get("ja", "")
    summary = ja.split("\n\n")[0]
    bullets = len(BULLET.findall(ja))
    return [
        *([] if doc.get("title") else ["no title"]),
        *([] if ja else ["no description"]),
        *language_problems(doc, languages),
        *([f"first paragraph is {len(summary)} characters (at most {SUMMARY_MAX})"] if len(summary) > SUMMARY_MAX else []),
        *([f"{bullets} bullets (at most {BULLETS_MAX}): move the rest to the guide"] if bullets > BULLETS_MAX else []),
        *body_problems(ja),
        *style_problems(ja),
    ]


def column_problems(column: dict, languages: tuple[str, ...]) -> list[str]:
    title = texts(column.get("title")).get("ja", "")
    ja = texts(column.get("description")).get("ja", "")
    return [
        *([] if column.get("title") else ["no title"]),
        *language_problems(column, languages),
        *([f"title is {len(title)} characters (at most {COLUMN_TITLE_MAX})"] if len(title) > COLUMN_TITLE_MAX else []),
        *(["title has parentheses: put values and joins in the description"] if PARENTHESES.search(title) else []),
        *([f"description is {len(ja)} characters (at most {COLUMN_MAX})"] if len(ja) > COLUMN_MAX else []),
        *body_problems(ja),
    ]


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def tabledoc_files(root: Path) -> tuple[dict, list[tuple[str, dict]], list[tuple[str, dict]]]:
    """The dataset, its schemas and its tables, with where each is described."""
    dataset = root / "tabledoc.yml"
    doc = load(dataset) if dataset.exists() else {}
    tables = sorted(p for p in root.rglob("*.tabledoc.yml") if "shared" not in p.relative_to(root).parts[:1])
    return (
        doc,
        [(f"tabledoc.yml: schema {schema.get('name')}", schema) for schema in doc.get("schemas") or []],
        [(str(path.relative_to(root)), load(path)) for path in tables],
    )


def fdl_v2_files(root: Path) -> tuple[dict, list[tuple[str, dict]], list[tuple[str, dict]]]:
    found = list(fdl_files.files(root))
    return (
        fdl_files.package(root),
        [(path, doc) for path, doc in found if "schema" in doc],
        # A file may give only the relations of a table that another file describes.
        [(path, doc) for path, doc in found if doc.keys() & {"title", "description", "columns"} and "table" in doc],
    )


def findings(root: Path, languages: tuple[str, ...] = LANGUAGES) -> list[str]:
    fdl_v2 = not (root / "tabledoc.yml").exists() and (root / "datapackage.json").exists()
    doc, schemas, tables = (fdl_v2_files if fdl_v2 else tabledoc_files)(root)
    return [
        *[f"{'datapackage.json' if fdl_v2 else 'tabledoc.yml'}: {p}" for p in (dataset_problems(doc, languages) if doc else [])],
        *[f"{place}: {p}" for place, schema in schemas for p in schema_problems(schema, languages)],
        *[
            line
            for place, table in tables
            for line in (
                *[f"{place}: {p}" for p in table_problems(table, languages)],
                *[
                    f"{place}: column {column.get('name')}: {p}"
                    for column in table.get("columns") or []
                    for p in column_problems(column, languages)
                ],
            )
        ],
    ]


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    strict = "--strict" in argv
    languages = tuple(argv[argv.index("--languages") + 1].split(",")) if "--languages" in argv else LANGUAGES
    root = Path(next((a for a in args if a not in {",".join(languages)}), "."))
    found = findings(root, languages)
    print("\n".join(found))
    print(f"descriptions: {len(found)} finding(s)")
    return 1 if strict and found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
