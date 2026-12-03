"""OKF-Core kg.db builder — optional semantic graph from config.kg.entities/edges.

Most projects don't need kg.db: config-driven ops (record/trend/orgchart/
cohort/query) read staff.db directly. Build kg.db only when you declare
entities/edges and want a persistent graph for custom tooling.

    python kg_etl.py            # build/refresh kg.db from config
    python kg_etl.py --check    # counts only
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from config import load_config

DB_PATH: Path = Path("data.db")
KG_PATH: Path = Path("kg.db")


def build() -> dict:
    cfg = load_config()
    src_path = Path(cfg.db.path)
    if not src_path.is_absolute():
        src_path = Path.cwd() / src_path
    if not src_path.exists():
        raise FileNotFoundError(f"source db not found: {src_path}")

    entities = cfg.kg.entities
    if not entities:
        return {"skipped": True,
                "reason": "no kg.entities declared in config"}

    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    kg = sqlite3.connect(KG_PATH)
    kg.execute("PRAGMA journal_mode=WAL")
    kg.execute("PRAGMA synchronous=NORMAL")
    try:
        kg.executescript("""
        DROP TABLE IF EXISTS edges; DROP TABLE IF EXISTS nodes;
        DROP TABLE IF EXISTS instances;
        CREATE TABLE nodes (
          id    INTEGER PRIMARY KEY,
          kind  TEXT NOT NULL,
          key   TEXT NOT NULL,
          attrs TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE edges (
          src INTEGER NOT NULL,
          dst INTEGER NOT NULL,
          kind TEXT NOT NULL);
        CREATE TABLE instances (
          ic          TEXT NOT NULL,
          course_name TEXT NOT NULL,
          course_type TEXT,
          venue       TEXT,
          organizer   TEXT,
          date_start  TEXT);
        CREATE INDEX nodes_kind ON nodes(kind);
        CREATE INDEX nodes_key  ON nodes(kind, key);
        CREATE INDEX edges_src  ON edges(src, kind);
        CREATE INDEX edges_dst  ON edges(dst, kind);
        CREATE INDEX inst_cdate ON instances(course_name, date_start);
        """)

        cache: dict[tuple[str, str], int] = {}
        edge_rows: list[tuple[int, int, str]] = []

        def node(kind: str, key: str, attrs: dict | None = None) -> int:
            k2 = (kind, str(key))
            if k2 in cache:
                return cache[k2]
            nid = kg.execute(
                "INSERT INTO nodes(kind, key, attrs) VALUES(?,?,?)",
                (kind, str(key),
                 json.dumps(attrs or {}, default=str))).lastrowid
            cache[k2] = int(nid)
            return int(nid)

        # materialise each declared entity kind from its table
        kind_ids: dict[str, dict[str, int]] = {}
        for ent in entities:
            cols = [ent.key, ent.label or ent.key, *ent.attrs]
            # de-dupe while preserving order
            seen: set[str] = set()
            cols = [c for c in cols if not (c in seen or seen.add(c))]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            rows = src.execute(f'SELECT {col_sql} FROM "{ent.table}"')
            id_map: dict[str, int] = {}
            for row in rows:
                d = dict(zip(cols, row))
                key = d[ent.key]
                attrs = {k: v for k, v in d.items() if k != ent.key}
                id_map[str(key)] = node(ent.kind, key, attrs)
            kind_ids[ent.kind] = id_map

        # edges via config join expressions: "child.col = parent.key"
        for edge in cfg.kg.edges:
            if not edge.join or " = " not in edge.join:
                continue
            left, right = [s.strip() for s in edge.join.split("=", 1)]
            # left: table.col or col (child side → src), right: parent
            def split_ref(ref: str) -> tuple[str, str]:
                if "." in ref:
                    t, c = ref.split(".", 1)
                    return t, c
                return "", ref
            lt, lc = split_ref(left)
            rt, rc = split_ref(right)
            # resolve src/dst entity kinds by table name
            src_ent = next((e for e in entities
                            if e.table == (lt or edge.src)), None)
            dst_ent = next((e for e in entities
                            if e.table == (rt or edge.dst)), None)
            if not src_ent or not dst_ent:
                continue
            src_map = kind_ids.get(src_ent.kind, {})
            dst_map = kind_ids.get(dst_ent.kind, {})
            pairs = src.execute(
                f'SELECT "{lc}", "{rc}" FROM "{src_ent.table}"'
                f' WHERE "{rc}" IS NOT NULL')
            for a, b in pairs:
                sa, db_ = src_map.get(str(a)), dst_map.get(str(b))
                if sa is not None and db_ is not None:
                    edge_rows.append((sa, db_, edge.kind))

        kg.executemany("INSERT INTO edges(src, dst, kind) VALUES(?,?,?)",
                       edge_rows)
        kg.commit()
        return check()
    finally:
        src.close()
        kg.close()


def check() -> dict:
    if not KG_PATH.exists():
        return {"exists": False}
    kg = sqlite3.connect(f"file:{KG_PATH}?mode=ro", uri=True)
    out: dict = {"exists": True}
    for t in ("nodes", "edges", "instances"):
        out[t] = kg.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    out["nodes_by_kind"] = dict(kg.execute(
        "SELECT kind, COUNT(*) FROM nodes GROUP BY kind ORDER BY kind"))
    out["edges_by_kind"] = dict(kg.execute(
        "SELECT kind, COUNT(*) FROM edges GROUP BY kind ORDER BY kind"))
    out["db_bytes"] = KG_PATH.stat().st_size
    kg.close()
    return out


if __name__ == "__main__":
    if "--check" in sys.argv:
        print(json.dumps(check(), indent=1))
    else:
        print(json.dumps(build(), indent=1))
