"""OKF-Core knowledge-graph query layer (config-driven, templated ops).

Op kinds: record / trend / orgchart / cohort / query — all declared in
config.kg.ops. Person/entity resolution uses config.kg.identity.
Reveal policy: names/IDs masked unless reveal=True.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from config import Config, KgOp

DB_PATH: Path = Path("data.db")
KG_PATH: Path = Path("kg.db")
CFG: Config | None = None

MASKED = "[REDACTED]"
OPS = ("record", "trend", "orgchart", "cohort", "query")  # kinds


class KgError(Exception):
    pass


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _kg() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{KG_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _clean(term: Any) -> str:
    return str(term or "").strip()


def resolve_entity(con: sqlite3.Connection, term: str,
                   limit: int = 8) -> sqlite3.Row:
    """Exact ID → digit-typo repair → name LIKE. Uses config identity."""
    assert CFG is not None
    ident = CFG.kg.identity
    table, id_col, name_col = ident.table, ident.id_column, ident.name_column
    digits = re.sub(r"\D", "", term)
    rows: list[sqlite3.Row] = []
    if digits:
        rows = con.execute(
            f'SELECT "{id_col}", "{name_col}" FROM "{table}"'
            f' WHERE "{id_col}" = ?', (term,)).fetchall()
        if not rows:
            rows = con.execute(
                f'SELECT "{id_col}", "{name_col}" FROM "{table}"'
                f' WHERE "{id_col}" = ?', (digits,)).fetchall()
        if not rows and ident.id_typo_repair and len(digits) >= 10:
            if len(digits) == 13:
                for i in range(13):
                    cand = digits[:i] + digits[i + 1:]
                    rows = con.execute(
                        f'SELECT "{id_col}", "{name_col}" FROM "{table}"'
                        f' WHERE "{id_col}" = ?', (cand,)).fetchall()
                    if rows:
                        break
            else:
                like = digits[:12] if len(digits) >= 12 else digits
                rows = con.execute(
                    f'SELECT "{id_col}", "{name_col}" FROM "{table}"'
                    f' WHERE "{id_col}" LIKE ? LIMIT ?',
                    (f"%{like}%", limit)).fetchall()

    # strip id-synonyms for name search
    name_term = term
    for syn in (ident.synonyms or ["ic", "no. ic", "id"]):
        name_term = re.sub(rf"\b{re.escape(syn)}\b", "", name_term,
                           flags=re.I)
    name_term = name_term.strip(" .-")
    if not rows and name_term:
        rows = con.execute(
            f'SELECT "{id_col}", "{name_col}" FROM "{table}"'
            f' WHERE "{name_col}" LIKE ? ORDER BY "{name_col}" LIMIT ?',
            (f"%{name_term}%", limit)).fetchall()
    if not rows:
        raise KgError(f"No matching record for '{term}'")
    if len(rows) > 1:
        cands = [f"{r[name_col]} ({r[id_col]})" for r in rows]
        raise KgError("Ambiguous name — pick one: " + " | ".join(cands))
    extra = f", {ident.extra_columns}" if ident.extra_columns else ""
    return con.execute(
        f'SELECT "{id_col}", "{name_col}"{extra} FROM "{table}"'
        f' WHERE "{id_col}" = ?', (rows[0][id_col],)).fetchone()


def run(op_name: str, params: dict | None = None, reveal: bool = True) -> dict:
    params = params or {}
    assert CFG is not None
    op = next((o for o in CFG.kg.ops if o.name == op_name), None)
    if op is None:
        known = ", ".join(o.name for o in CFG.kg.ops)
        raise KgError(f"unknown op {op_name!r} (known: {known})")
    con = _db()
    try:
        target = _clean(params.get("target") or params.get("agency"))
        metric = _clean(params.get("metric")).lower()
        course = _clean(params.get("course"))
        year = _clean(params.get("year"))

        if op.kind == "orgchart":
            return orgchart(con, op, target)
        if op.kind == "trend":
            return trend(con, op, target, metric, reveal)
        if not target:
            raise KgError("Param 'target' is required")
        person = resolve_entity(con, target)
        if op.kind == "record":
            return record(con, op, person, reveal)
        if op.kind == "cohort":
            return cohort(con, op, person, reveal, course=course, year=year)
        if op.kind == "query":
            return query_op(con, op, person, reveal)
        raise KgError(f"unhandled op kind {op.kind!r}")
    finally:
        con.close()


def _person_view(row: sqlite3.Row, reveal: bool) -> dict:
    keys = row.keys()
    ident = CFG.kg.identity if CFG else None
    id_col = ident.id_column if ident else "id"
    name_col = ident.name_column if ident else "name"
    out = {k: row[k] for k in keys}
    name = out.get(name_col) or ""
    out["id"] = out.get(id_col)
    out["name"] = name if reveal else MASKED
    out["label"] = out["name"]
    return out


# ------------------------------------------------------------------- record
def record(con: sqlite3.Connection, op: KgOp, person: sqlite3.Row,
           reveal: bool) -> dict:
    ident = CFG.kg.identity
    entity_id = person[ident.id_column]
    sections = []
    for sec in op.sections:
        try:
            cur = con.execute(sec.sql, (entity_id,))
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [list(r) for r in cur.fetchall()]
        except sqlite3.Error as exc:
            sections.append({"title": sec.title, "error": str(exc),
                             "columns": [], "rows": []})
            continue
        # mask sensitive values in section rows via value-shape? handled
        # server-side in app when reveal=false — here we always return raw
        # and let app.mask_kg apply. Keep raw; app masks.
        sections.append({"title": sec.title, "columns": cols, "rows": rows})
    return {"op": op.name, "kind": "record",
            "entity": _person_view(person, reveal),
            "sections": sections}


# -------------------------------------------------------------------- trend
def trend(con: sqlite3.Connection, op: KgOp, target: str, metric: str,
          reveal: bool) -> dict:
    if not metric:
        metric = next(iter(op.metrics), "")
    if metric not in op.metrics:
        raise KgError(
            f"metric '{metric}' invalid ({', '.join(op.metrics)})")
    m = op.metrics[metric]
    ident = CFG.kg.identity

    # try entity first; ambiguous names must surface (not fall through
    # to the org-aggregate path)
    person = None
    try:
        person = resolve_entity(con, target)
    except KgError as exc:
        if "Ambiguous" in str(exc) or "ambiguous" in str(exc):
            raise
        person = None

    if person is not None:
        eid = person[ident.id_column]
        col_probe = con.execute(
            f'PRAGMA table_info("{m.table}")').fetchall()
        col_names = {r[1] for r in col_probe}
        fk_col = next(
            (c for c in (ident.id_column, "ic", "id", "person_id", "staff_id")
             if c in col_names), None)
        if fk_col is None:
            raise KgError(
                f"cannot find FK column on '{m.table}' for trend")
        agg = m.agg.upper()
        pts = [[int(y), round(float(v), 1)] for y, v in con.execute(
            f'SELECT year, {agg}({m.column}) FROM "{m.table}"'
            f' WHERE "{fk_col}" = ? GROUP BY year ORDER BY year', (eid,))]
        title = (f"{metric} trend — "
                 f"{person[ident.name_column] if reveal else MASKED}")
    else:
        # org aggregate: match target against hierarchy columns on identity
        # table, then join metric table via inferred fk
        ident_tbl = ident.table
        hcol = None
        for cand_col in (CFG.kg.ops and _hierarchy_cols(op) or []):
            hit = con.execute(
                f'SELECT 1 FROM "{ident_tbl}" WHERE "{cand_col}" = ?'
                f' LIMIT 1', (target,)).fetchone()
            if hit:
                hcol = cand_col
                break
        if hcol is None:
            raise KgError(f"No entity or group matching '{target}'")
        col_probe = con.execute(
            f'PRAGMA table_info("{m.table}")').fetchall()
        col_names = {r[1] for r in col_probe}
        fk_col = next(
            (c for c in (ident.id_column, "ic", "id", "person_id")
             if c in col_names), None)
        if fk_col is None:
            raise KgError(f"cannot find FK column on '{m.table}'")
        agg = m.agg.upper()
        pts = [[int(y), round(float(v), 1)] for y, v in con.execute(
            f'SELECT t.year, {agg}(t.{m.column})'
            f' FROM "{m.table}" t'
            f' JOIN "{ident_tbl}" s ON s."{ident.id_column}" = t."{fk_col}"'
            f' WHERE s."{hcol}" = ? GROUP BY t.year ORDER BY t.year',
            (target,))]
        title = f"{metric} trend — {target}"

    if not pts:
        raise KgError(f"No data for metric '{metric}'")
    return {
        "op": op.name, "kind": "trend", "title": title,
        "unit": m.unit or metric,
        "labels": [str(p[0]) for p in pts],
        "values": [p[1] for p in pts],
        "points": pts,
    }


def _hierarchy_cols(op: KgOp) -> list[str]:
    return list(op.hierarchy or [])


# ----------------------------------------------------------------- orgchart
def orgchart(con: sqlite3.Connection, op: KgOp, target: str) -> dict:
    """Walk config hierarchy columns (or FK chain) as a tree."""
    ident = CFG.kg.identity
    levels = op.hierarchy or []
    nodes: list[dict] = []
    edges: list[dict] = []

    def add_node(nid: str, label: str, kind: str, value: int) -> None:
        nodes.append({"id": nid, "label": label, "kind": kind,
                      "value": value})

    if not levels:
        # fall back: ministry→agency style from FK edges is overkill;
        # just list distinct values of first identity text column
        raise KgError("orgchart op needs a 'hierarchy' column list")

    # full tree when no target: nested GROUP BY along hierarchy
    if not target:
        # build chains by successive grouping
        # level0 → level1 → ... using SQL recursive-ish approach: group all
        cols_sql = ", ".join(f'"{c}"' for c in levels)
        q = con.execute(
            f'SELECT {cols_sql}, COUNT(*) n FROM "{ident.table}"'
            f' WHERE ' + " AND ".join(f'COALESCE("{c}",\'\') != \'\''
                                      for c in levels) +
            f' GROUP BY {cols_sql} ORDER BY n DESC LIMIT 500')
        seen_nodes: set[str] = set()
        for row in q:
            vals = [row[c] for c in levels]
            for i, v in enumerate(vals):
                nid = "|".join(str(x) for x in vals[:i + 1])
                if nid not in seen_nodes:
                    seen_nodes.add(nid)
                    add_node(nid, str(v), levels[i], 0)
                if i > 0:
                    parent = "|".join(str(x) for x in vals[:i])
                    edges.append({"from": parent, "to": nid})
        # set value = leaf counts on leaves, roll up not required for viz
        return {"op": op.name, "kind": "orgchart", "layout": "hier_UD",
                "nodes": nodes, "edges": edges}

    # target subtree: find which level the target matches
    match_level = None
    for i, c in enumerate(levels):
        hit = con.execute(
            f'SELECT 1 FROM "{ident.table}" WHERE "{c}" = ? LIMIT 1',
            (target,)).fetchone()
        if hit:
            match_level = i
            break
    if match_level is None:
        # fuzzy
        for i, c in enumerate(levels):
            hit = con.execute(
                f'SELECT 1 FROM "{ident.table}" WHERE "{c}" LIKE ? LIMIT 1',
                (f"%{target}%",)).fetchone()
            if hit:
                match_level = i
                target = con.execute(
                    f'SELECT "{c}" FROM "{ident.table}" WHERE "{c}" LIKE ?'
                    f' LIMIT 1', (f"%{target}%",)).fetchone()[0]
                break
    if match_level is None:
        raise KgError(f"No org unit matching '{target}'")

    root = "|".join(str(target) if i == match_level else "*"
                    for i in range(len(levels)))
    # actually simpler: filter rows where levels[match_level] = target,
    # then emit remaining deeper levels as children
    deeper = levels[match_level + 1:]
    add_node(str(target), str(target), levels[match_level], 0)
    if deeper:
        cols_sql = ", ".join(f'"{c}"' for c in deeper)
        q = con.execute(
            f'SELECT {cols_sql}, COUNT(*) n FROM "{ident.table}"'
            f' WHERE "{levels[match_level]}" = ?'
            + (" AND " + " AND ".join(
                f'COALESCE("{c}",\'\') != \'\'' for c in deeper)
               if deeper else "") +
            f' GROUP BY {cols_sql} ORDER BY n DESC LIMIT 100', (target,))
        seen: set[str] = {str(target)}
        for row in q:
            path = str(target)
            for i, c in enumerate(deeper):
                v = row[c]
                if v is None or str(v) == "":
                    break
                path = f"{path}|{v}"
                if path not in seen:
                    seen.add(path)
                    add_node(path, str(v), c, int(row["n"]) if i == len(deeper) - 1 else 0)
                    edges.append({"from": path.rsplit("|", 1)[0], "to": path})
    return {"op": op.name, "kind": "orgchart", "layout": "hier_UD",
            "nodes": nodes, "edges": edges}


# ------------------------------------------------------------------- cohort
def cohort(con: sqlite3.Connection, op: KgOp, person: sqlite3.Row,
           reveal: bool, course: str = "", year: str = "") -> dict:
    ident = CFG.kg.identity
    eid = person[ident.id_column]
    gt, gk, mk = op.group_table, op.group_key, op.member_key
    if not (gt and gk and mk):
        raise KgError("cohort op needs group_table, group_key, member_key")

    if course:
        conds, args = [f'"{gk}" LIKE ?'], [f"%{course}%"]
        if year:
            conds.append("substr(date_start,1,4) = ?")
            args.append(year)
        rows = con.execute(
            f'SELECT "{gk}" AS g, date_start FROM "{gt}"'
            f' WHERE ' + " AND ".join(conds) +
            f' GROUP BY "{gk}", date_start ORDER BY date_start DESC LIMIT 4',
            args).fetchall()
    else:
        rows = con.execute(
            f'SELECT "{gk}" AS g, date_start FROM "{gt}"'
            f' WHERE "{mk}" = ? ORDER BY date_start DESC LIMIT 3',
            (eid,)).fetchall()

    groups = []
    for inst in rows:
        title, day = inst["g"], inst["date_start"]
        if reveal:
            ids = [r[0] for r in con.execute(
                f'SELECT DISTINCT "{mk}" FROM "{gt}"'
                f' WHERE "{gk}" = ? AND date_start = ? AND "{mk}" != ?'
                f' LIMIT 80', (title, day, eid))]
            attendees = []
            if ids:
                id_col = ident.id_column
                name_col = ident.name_column
                for i in range(0, len(ids), 60):
                    chunk = ids[i:i + 60]
                    ph = ",".join("?" * len(chunk))
                    # chunk ids are mk values; they may equal id_column
                    att = con.execute(
                        f'SELECT "{id_col}", "{name_col}" FROM "{ident.table}"'
                        f' WHERE "{id_col}" IN ({ph}) ORDER BY "{name_col}"',
                        chunk).fetchall()
                    attendees.extend(
                        {"id": a[id_col], "name": a[name_col],
                         "label": a[name_col]} for a in att)
        else:
            n = con.execute(
                f'SELECT COUNT(DISTINCT "{mk}") FROM "{gt}"'
                f' WHERE "{gk}" = ? AND date_start = ?',
                (title, day)).fetchone()[0]
            attendees = [{"id": MASKED, "name": MASKED, "label": MASKED}] * n
        groups.append({"course_name": title, "date_start": day,
                       "attendees": attendees})
    return {"op": op.name, "kind": "cohort",
            "entity": _person_view(person, reveal),
            "groups": groups}


# -------------------------------------------------------------------- query
def query_op(con: sqlite3.Connection, op: KgOp, person: sqlite3.Row,
             reveal: bool) -> dict:
    ident = CFG.kg.identity
    eid = person[ident.id_column]
    try:
        cur = con.execute(op.sql, (eid,))
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [list(r) for r in cur.fetchall()]
    except sqlite3.Error as exc:
        raise KgError(f"query failed: {exc}")
    return {"op": op.name, "kind": "query", "render": op.render,
            "entity": _person_view(person, reveal),
            "columns": cols, "rows": rows}


def build_kg_db() -> dict:
    """Optional: build kg.db from config.kg.entities/edges.
    Returns sanity counts. No-op structure if entities empty."""
    from kg_etl import build
    return build()
