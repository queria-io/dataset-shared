"""Adapt Queria's legacy declarations on the build copy, never in the checkout."""

from copy import deepcopy
from functools import cache
import subprocess
from urllib.parse import urlsplit

NS = "https://queria.io/ns#"
CLASSES = {"https://schema.org/Country": "country"}


def uri(name):
    if not isinstance(name, str) or not name or any(c.isspace() for c in name):
        raise ValueError(f"Invalid identifier {name!r}")
    return NS + name


def term(field):
    """Return a short name for known classes. Never infer an ID from an unrelated URI."""
    old = field.get("fdl:entity", field.get("entity"))
    if "rdfType" not in field:
        return old
    value = field["rdfType"]
    if not isinstance(value, str) or not urlsplit(value).scheme or any(c.isspace() for c in value):
        raise ValueError(f"Invalid rdfType {value!r}")
    if value.startswith(NS):
        name = value[len(NS):]
        if not name or ":" in name or "#" in name:
            raise ValueError("Invalid identifier after " + NS)
    else:
        name = CLASSES.get(value, value)
    if old is not None and old != name:
        raise ValueError(f"Conflicting entity {old} and rdfType {value}")
    return name


@cache
def supported(binary):
    import upstreams

    if not upstreams.unified(binary):
        return False
    help_text = subprocess.check_output([binary, "config", "migrate", "--help"], text=True)
    return "rdfType" in help_text


def _move(record, key):
    if key in record:
        new = "queria:" + key
        if new in record and record[new] != record[key]:
            raise ValueError(f"Conflicting {key} and {new}")
        record[new] = record.pop(key)


def convert(package, tables, *, detached=False):
    """Convert in memory for both schema checks and staged builds. None means lock only."""
    package = package.copy()
    _move(package, "entities")
    definitions = []
    registers = []
    for source in package.pop("queria:entities", []):
        entry = source.copy()
        if "register" in entry:
            registers.append((entry["name"], entry.pop("register")))
            if entry.keys() == {"name"}:
                continue
        definitions.append(entry)
    if definitions:
        package["queria:entities"] = definitions
    if tables is None:
        return package
    by_column = {}
    for table in tables:
        _move(table, "relations")
        for field in table.get("columns") or []:
            name = term(field)
            if "entity" in field:
                field.setdefault("rdfType", uri(field.pop("entity")))
            if field.get("role") == "entity":
                if not name:
                    raise ValueError("role: entity requires an identifier")
                del field["role"]
            _move(field, "form")
            if detached:
                _move(field, "dimension")
            if name:
                by_column[table["table"], field["name"]] = (name, table)
    for name, register in registers:
        table_name = register["table"]
        field, table = by_column.get((table_name, register["column"]), (None, None))
        if field != name:
            raise ValueError(f"Missing or conflicting register column for {name} in {table_name}")
        value = {k: v for k, v in register.items() if k != "table"}
        if table.setdefault("queria:register", value) != value:
            raise ValueError(f"Conflicting registers in {table_name}")
    return package


def move_hidden(record):
    _move(record, "hidden")
    if "queria:hidden" in record and not isinstance(record["queria:hidden"], bool):
        raise ValueError("queria:hidden must be a boolean")


def stage(root, package, *, detached=False):
    """Convert only the modified headers and preserve Markdown bodies."""
    import fdl_files
    import yaml

    files = {root / path: table for path, table in fdl_files.files(root) if detached or "table" in table}
    before = deepcopy(files)
    result = convert(package, [table for table in files.values() if "table" in table], detached=detached)
    for path, table in files.items():
        if detached:
            move_hidden(table)
        if table == before[path]:
            continue
        header = yaml.safe_dump(table, allow_unicode=True, sort_keys=False)
        if path.suffix == ".md":
            body = path.read_text(encoding="utf-8").split("---\n", 2)[2]
            header = "---\n" + header + "---\n" + body
        path.write_text(header, encoding="utf-8")
    return result


def validate(package):
    """Check table-local references on the actual committed columns before pushing."""
    seen = set()
    for table in package.get("resources", []):
        columns = {f["name"]: f for f in (table.get("schema") or {}).get("fields", [])}
        for column in columns.values():
            if "queria:form" in column and (column["queria:form"] != "name" or not term(column)):
                raise ValueError(f"Invalid queria:form on {table['name']}.{column['name']}")

        def identifier(name):
            field = columns.get(name, {})
            if not term(field) or field.get("queria:form", field.get("fdl:form")) == "name":
                raise ValueError(f"Missing identifier column {table['name']}.{name}")
            return term(field)

        if "queria:register" in table:
            ref = table["queria:register"]
            if not isinstance(ref, dict) or "column" not in ref or ref.keys() - {"column", "label"}:
                raise ValueError(f"Invalid register on {table['name']}")
            if "label" in ref and (not isinstance(ref["label"], str) or ref["label"] not in columns):
                raise ValueError(f"Unknown register label on {table['name']}")
            key = ref["column"]
            if not isinstance(key, str) or key not in columns:
                raise ValueError(f"Missing identifier column {table['name']}.{key}")
            # A table-local value label need not define or refer to a vocabulary class.
            # Registers moved from a legacy entity still require that entity in convert().
            if term(columns[key]) is None:
                if "label" not in ref or columns[key].get("fdl:form") == "name":
                    raise ValueError(f"Missing identifier column {table['name']}.{key}")
            else:
                name = identifier(key)
                if name in seen:
                    raise ValueError(f"Duplicate register for {name}")
                seen.add(name)
        relations = table.get("queria:relations", [])
        if not isinstance(relations, list):
            raise ValueError(f"Expected an array of relations on {table['name']}")
        for link in relations:
            if (not isinstance(link, dict) or link.keys() != {"subject", "property", "object"}
                    or not all(isinstance(v, str) and v.strip() for v in link.values())):
                raise ValueError(f"Invalid relation on {table['name']}")
            identifier(link["subject"])
            identifier(link["object"])
    return seen
