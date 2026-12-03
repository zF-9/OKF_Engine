"""SQLite schema introspection, LLM schema-prompt builder, and read-only SQL guards.

Generic across any SQLite database: table/column/enum docs and join recipes
are auto-generated; domain notes come from the config overlay.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

MAX_ROWS = 300
EXEC_TIMEOUT_SECONDS = 10.0
ENUM_DISTINCT_CAP = 25

DB_PATH: Path = Path("data.db")  # set by app from config


class SqlGuardError(Exception):
    pass


# ------------------------------------------------------------------ introspect

def _connect(path: Path | None = None) -> sqlite3.Connection:
    p = path or DB_PATH
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def introspect(path: Path | None = None) -> dict[str, Any]:
    """Full structural scan of a SQLite database.

    Returns {
      tables: [{name, rows, columns: [{name, type, pk, notnull, sample_enum}],
                fk_out: [{col, ref_table, ref_col}]}],
      fk_edges: [{from_table, from_col, to_table, to_col, source}],
      pk_map: {table: pk_col_or_cols}
    }
    """
    con = _connect(path)
    try:
        table_names = [
            r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name")
        ]
        tables = []
        pk_map: dict[str, Any] = {}
        for t in table_names:
            info = con.execute(f"PRAGMA table_info('{t}')").fetchall()
            cols = []
            pks = []
            for c in info:
                d = dict(c)
                if d["pk"]:
                    pks.append(d["name"])
                cols.append({
                    "name": d["name"],
                    "type": d["type"] or "TEXT",
                    "pk": bool(d["pk"]),
                    "notnull": bool(d["notnull"]),
                    "sample_enum": [],
                })
            pk_map[t] = pks[0] if len(pks) == 1 else (pks or None)
            try:
                n = con.execute(f"SELECT COUNT(*) FROM '{t}'").fetchone()[0]
            except sqlite3.Error:
                n = 0
            # low-cardinality TEXT columns → sample values (enum hints)
            for col in cols:
                if (col["type"].upper().startswith("TEXT")
                        or col["type"] == ""):
                    try:
                        nd = con.execute(
                            f'SELECT COUNT(DISTINCT "{col["name"]}")'
                            f' FROM "{t}"').fetchone()[0]
                        if 0 < nd <= ENUM_DISTINCT_CAP:
                            vals = [
                                r[0] for r in con.execute(
                                    f'SELECT DISTINCT "{col["name"]}"'
                                    f' FROM "{t}"'
                                    f' WHERE "{col["name"]}" IS NOT NULL'
                                    f' ORDER BY 1 LIMIT {ENUM_DISTINCT_CAP}')
                            ]
                            col["sample_enum"] = [str(v) for v in vals]
                    except sqlite3.Error:
                        pass
            # explicit FKs
            fk_out = []
            for fk in con.execute(f"PRAGMA foreign_key_list('{t}')"):
                fk_out.append({
                    "col": fk[3], "ref_table": fk[2], "ref_col": fk[4],
                    "source": "pragma",
                })
            tables.append({
                "name": t, "rows": n, "columns": cols, "fk_out": fk_out,
            })

        # name-matching join inference (no explicit FKs in most dumps)
        pk_by_table = {}
        for t, pk in pk_map.items():
            if isinstance(pk, list):
                pk_by_table[t] = pk[0] if pk else None
            else:
                pk_by_table[t] = pk
        pk_by_table = {t: pk for t, pk in pk_by_table.items() if pk}
        fk_edges = []
        seen = set()
        for tb in tables:
            for fk in tb["fk_out"]:
                key = (tb["name"], fk["col"], fk["ref_table"], fk["ref_col"])
                if key not in seen:
                    seen.add(key)
                    fk_edges.append({
                        "from_table": tb["name"], "from_col": fk["col"],
                        "to_table": fk["ref_table"], "to_col": fk["ref_col"],
                        "source": "pragma",
                    })
            for col in tb["columns"]:
                cn = col["name"].lower()
                for rt, pk in pk_by_table.items():
                    if rt == tb["name"]:
                        continue
                    # only join INTO a true unique key (parent PK unique);
                    # otherwise every child .ic matches every other child
                    try:
                        u = con.execute(
                            f'SELECT COUNT(DISTINCT "{pk}") c,'
                            f' COUNT(*) n FROM "{rt}"').fetchone()
                        if u["c"] != u["n"] or u["n"] == 0:
                            continue
                    except sqlite3.Error:
                        continue
                    match = (
                        cn == pk.lower()
                        or cn == rt.lower()
                        or cn.endswith(f"_{pk.lower()}")
                        or cn.endswith(f"_{rt.lower()}")
                    )
                    # common pattern: <child>.ic → staff.ic_new (parent
                    # PK is ic_new but child column is just "ic")
                    if not match and pk.lower() in ("ic_new", "ic", "id"):
                        if cn in ("ic", "ic_new", f"{rt}_ic", f"{rt}_id"):
                            match = True
                    if match:
                        key = (tb["name"], col["name"], rt, pk)
                        if key in seen:
                            continue
                        seen.add(key)
                        fk_edges.append({
                            "from_table": tb["name"],
                            "from_col": col["name"],
                            "to_table": rt, "to_col": pk,
                            "source": "name",
                        })
        return {"tables": tables, "fk_edges": fk_edges, "pk_map": pk_map}
    finally:
        con.close()


def db_health(path: Path | None = None) -> dict[str, int]:
    con = _connect(path)
    try:
        names = [
            r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name")
        ]
        return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for t in names}
    finally:
        con.close()


# ------------------------------------------------------------ schema prompt

def _fmt_enum(vals: list[str], limit: int = 12) -> str:
    shown = vals[:limit]
    extra = len(vals) - len(shown)
    s = ", ".join(f"'{v}'" for v in shown)
    if extra > 0:
        s += f", … (+{extra} more)"
    return s


def _col_doc(col: dict) -> str:
    line = f"  {col['name']:<28} {col['type'] or 'TEXT'}"
    if col["pk"]:
        line += "  PK"
    if col.get("sample_enum"):
        line += f"  values: {_fmt_enum(col['sample_enum'])}"
    return line


def build_schema_prompt(path: Path | None = None,
                        overlay: Any = None) -> str:
    """Auto-generated SCHEMA_PROMPT for the SQL model.

    overlay: config.schema — scope / constant_columns / patterns / rules.
    """
    meta = introspect(path)
    tables = meta["tables"]
    edges = meta["fk_edges"]
    pk_map = meta["pk_map"]

    out: list[str] = []
    out.append("You may query ONLY these tables (SQLite, all columns shown).")
    if overlay is not None and getattr(overlay, "scope", ""):
        out.append(f"\nSCOPE: {overlay.scope.strip()}")

    # join recipes from detected edges
    recipes: list[str] = []
    by_src: dict[str, list] = {}
    for e in edges:
        by_src.setdefault(e["from_table"], []).append(e)
    for e in edges:
        pt = e["to_table"]
        ct = e["from_table"]
        c_pk = pk_map.get(pt)
        if not c_pk or not isinstance(c_pk, str):
            continue
        # find a name-ish column on child for display
        child_cols = next(t for t in tables if t["name"] == ct)["columns"]
        name_col = next(
            (c["name"] for c in child_cols
             if c["name"].lower() in ("name", "title", "label", "course_name",
                                      "post", "exam_title")),
            child_cols[0]["name"] if child_cols else "rowid")
        parent_cols = next(t for t in tables if t["name"] == pt)["columns"]
        p_name = next(
            (c["name"] for c in parent_cols
             if c["name"].lower() in ("name", "title", "label")), c_pk)
        recipes.append(
            f"  SELECT p.{p_name}, c.*\n"
            f"  FROM {ct} c JOIN {pt} p ON p.{c_pk} = c.{e['from_col']}"
            f"  LIMIT 10;")

    for t in tables:
        out.append(
            f"\nTABLE {t['name']} ({t['rows']:,} rows)"
            + ("  [PK: " + ", ".join(
                [c["name"] for c in t["columns"] if c["pk"]]) + "]"
               if any(c["pk"] for c in t["columns"]) else ""))
        for c in t["columns"]:
            out.append(_col_doc(c))
        if t["fk_out"]:
            for fk in t["fk_out"]:
                out.append(
                    f"  FK: {t['name']}.{fk['col']} -> "
                    f"{fk['ref_table']}.{fk['ref_col']}")

    # join graph summary
    if edges:
        out.append("\nJOIN GRAPH (child -> parent):")
        for e in edges:
            arrow = "explicit FK" if e["source"] == "pragma" else "inferred"
            out.append(
                f"  {e['from_table']}.{e['from_col']} -> "
                f"{e['to_table']}.{e['to_col']}  ({arrow})")

    # generated few-shot recipes
    if recipes:
        out.append("\nJOIN EXAMPLES (follow this pattern):")
        out.extend(recipes)

    # overlay bits
    if overlay is not None:
        if getattr(overlay, "constant_columns", None):
            out.append("\nCONSTANT COLUMNS (single value; not useful for"
                       " GROUP BY breakdowns):")
            for col, note in overlay.constant_columns.items():
                out.append(f"  {col}: {note}")
        if getattr(overlay, "patterns", "") and overlay.patterns.strip():
            out.append("\nEXAMPLE QUERIES:\n" + overlay.patterns.strip())
        if getattr(overlay, "rules", "") and overlay.rules.strip():
            out.append("\nRULES:\n" + overlay.rules.strip())

    out.append("""
Rules:
- Generate ONE SQLite SELECT statement only. No DML/DDL.
- Strings are exact values from the data (case-sensitive). Use LIKE '%..%'
  for fuzzy matching.
- SQLite has NO YEAR(), NO NOW(), NO CURDATE(). Use substr(col,1,4) or
  strftime('%Y', col). CAST(...) AS INTEGER for numeric compare.
- Always add an explicit LIMIT (max 300) when selecting rows; omit LIMIT
  only for pure aggregate queries like COUNT(*).
- DANGER: joining a child table multiplies parent rows. Counting/averaging
  parent properties queries ONLY the parent - no JOIN. Join a child only
  when the question needs its columns.
- When aggregating over child rows, GROUP BY the parent identity and
  include its name column in GROUP BY; count distinct parents with
  COUNT(DISTINCT x.<pk>), never COUNT(*).
- Answer statistics questions with aggregates (COUNT/AVG/MIN/MAX/GROUP BY),
  never row dumps.
- List requests ('list', 'show all', 'senaraikan', …) use LIMIT 300.""")
    return "\n".join(out)


# ---------------------------------------------------------------- SQL guards

_DML_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|vacuum|replace"
    r"|grant|revoke|pragma|reindex)\b", re.IGNORECASE)


def extract_sql(text: str) -> str:
    """Pull the SQL statement out of an LLM reply."""
    m = re.search(r"```\w*\s*(.*?)\s*```", text, re.DOTALL)
    candidate = m.group(1) if m else text
    stripped = candidate.strip().strip("` \n")
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("sql"), str):
                candidate = obj["sql"]
        except (json.JSONDecodeError, ValueError):
            pass
    m = re.search(r"\bSELECT\b.*", candidate, re.IGNORECASE | re.DOTALL)
    if not m:
        raise SqlGuardError("no SELECT statement found in model reply")
    sql = m.group(0).strip().rstrip(";`") + ";"
    return sql


def validate_sql(sql: str) -> str:
    if ";" in sql[:-1]:
        raise SqlGuardError("only a single statement is allowed")
    if _DML_RE.search(sql):
        raise SqlGuardError("read-only SELECT queries only")
    if not sql.lower().lstrip(" \r\n(").startswith("select"):
        raise SqlGuardError("query must start with SELECT")
    return sql


def read_only_connection() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con


def execute_sql(sql: str, max_rows: int = MAX_ROWS):
    """Run a SELECT read-only with step-based timeout.
    Returns (columns, rows, truncated)."""
    con = read_only_connection()
    deadline = {"t": EXEC_TIMEOUT_SECONDS, "steps": 0}
    _lock = threading.Lock()

    def progress():
        with _lock:
            deadline["steps"] += 1
        return 0

    con.set_progress_handler(progress, 5000)
    started = time.time()
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = []
        truncated = False
        while True:
            with _lock:
                if time.time() - started > deadline["t"]:
                    con.interrupt()
                    raise SqlGuardError("query timed out")
            batch = cur.fetchmany(50)
            if not batch:
                break
            for r in batch:
                rows.append([None if r[i] is None else r[i]
                             for i in range(len(cols))])
                if len(rows) >= max_rows:
                    truncated = True
                    break
            if truncated:
                break
        return cols, rows, truncated
    except sqlite3.Error as exc:
        raise SqlGuardError(f"SQLite error: {exc}") from exc
    finally:
        con.close()


_LIMIT_MATCH = re.compile(
    r"\blimit\s+(\d+)(\s+offset\s+\d+)?\s*;?\s*$", re.IGNORECASE)


def limit_value(sql: str):
    m = _LIMIT_MATCH.search(sql.strip())
    return int(m.group(1)) if m else None


def replace_limit(sql: str, new_limit: int) -> str:
    core = _LIMIT_MATCH.sub("", sql.strip()).rstrip(";").strip()
    return f"{core} LIMIT {new_limit};"


def strip_limit(sql: str, append_semicolon: bool = True) -> str:
    core = _LIMIT_MATCH.sub("", sql.strip()).rstrip(";").strip()
    return core + ";" if append_semicolon else core


def count_total(sql: str) -> int:
    """True result-row count of the same SELECT with LIMIT stripped.
    Returns -1 if uncountable."""
    con = read_only_connection()
    started = time.time()

    def progress():
        return 1 if time.time() - started > EXEC_TIMEOUT_SECONDS * 3 else 0

    con.set_progress_handler(progress, 5000)
    try:
        core = strip_limit(sql, append_semicolon=False)
        value = con.execute(
            f"SELECT COUNT(*) FROM ({core})").fetchone()[0]
        return int(value)
    except Exception:
        return -1
    finally:
        con.close()


if __name__ == "__main__":
    # CLI: python schema.py [db_path]  → print introspection summary
    import sys
    p = Path(sys.argv[1]) if len(sys.argv) > 1 else DB_PATH
    meta = introspect(p)
    print(f"tables: {len(meta['tables'])}, "
          f"fk_edges: {len(meta['fk_edges'])}")
    for t in meta["tables"]:
        print(f"  {t['name']:30} {t['rows']:>8,} rows  "
              f"{len(t['columns'])} cols")
    for e in meta["fk_edges"]:
        print(f"  {e['from_table']}.{e['from_col']} -> "
              f"{e['to_table']}.{e['to_col']} ({e['source']})")
