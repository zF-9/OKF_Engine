"""Auto-generate static/map-data.json from SQLite introspection.

Tables become nodes; explicit FKs and name-matched joins become edges.
No hand-authored GML required.

    python knowledge_map.py [db_path] [--out static/map-data.json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from config import load_config
from schema import introspect

ROOT = Path(__file__).parent

# heuristic domain keywords → domain label (fallback Misc)
_DOMAIN_HINTS = [
    (r"train|kursus|course|latihan", "Training"),
    (r"salary|gaji|pay|finance|bank|loan", "Finance"),
    (r"perf|score|skor|apprais|skt|lnpt|markah", "Performance"),
    (r"appoint|post|grade|career|promotion", "Career"),
    (r"exam|peperiksaan", "Examinations"),
    (r"staff|person|employee|staff|user", "People"),
    (r"org|ministry|agency|dept|unit|branch|station", "Organisation"),
    (r"leave|cuti|absence", "Leave"),
    (r"family|spouse|child|keluarga", "Family"),
    (r"address|location|place|district|region", "Location"),
]


def classify_domain(table: str, overrides: list | None = None) -> str:
    if overrides:
        for ov in overrides:
            if ov.match and re.search(ov.match, table, re.I):
                return ov.domain
    t = table.lower()
    for pat, dom in _DOMAIN_HINTS:
        if re.search(pat, t):
            return dom
    return "Misc"


def classify_node_kind(table: str, in_degree: int, rows: int,
                       has_pk: bool) -> str:
    if in_degree >= 5:
        return "core_hub"
    if in_degree >= 2:
        return "entity"
    if rows <= 50 and has_pk:
        return "lookup"
    if rows > 10000:
        return "data"
    return "entity"


def build_map(path: Path | None = None) -> dict:
    cfg = None
    try:
        cfg = load_config()
        if path is None:
            path = Path(cfg.db.path)
            if not path.is_absolute():
                path = Path.cwd() / path
            overrides = cfg.map.domains
        else:
            overrides = []
    except Exception:
        overrides = []
    if path is None:
        raise SystemExit("no db path")

    meta = introspect(path)
    tables = meta["tables"]
    edges_raw = meta["fk_edges"]

    # in-degree for hub detection
    in_deg: dict[str, int] = {}
    for e in edges_raw:
        in_deg[e["to_table"]] = in_deg.get(e["to_table"], 0) + 1

    nodes = []
    id_of: dict[str, int] = {}
    for i, t in enumerate(tables, 1):
        id_of[t["name"]] = i
        pk_cols = [c["name"] for c in t["columns"] if c["pk"]]
        # note: column list summary
        col_names = ", ".join(c["name"] for c in t["columns"][:12])
        if len(t["columns"]) > 12:
            col_names += ", …"
        note = f"{t['rows']:,} rows · columns: {col_names}"
        nodes.append({
            "id": i,
            "label": t["name"],
            "type": classify_node_kind(t["name"], in_deg.get(t["name"], 0),
                                       t["rows"], bool(pk_cols)),
            "domain": classify_domain(t["name"], overrides),
            "note": note,
            "rows": t["rows"],
        })

    edges = []
    seen: set[tuple] = set()
    for e in edges_raw:
        key = (e["from_table"], e["from_col"], e["to_table"], e["to_col"])
        if key in seen:
            continue
        seen.add(key)
        if e["from_table"] not in id_of or e["to_table"] not in id_of:
            continue
        edges.append({
            "from": id_of[e["from_table"]],
            "to": id_of[e["to_table"]],
            "label": f"{e['from_table']}.{e['from_col']} -> "
                     f"{e['to_table']}.{e['to_col']}",
            "weight": 1.0 if e["source"] == "pragma" else 0.6,
            "kind": "primary" if e["source"] == "pragma" else "lookup",
        })

    return {"nodes": nodes, "edges": edges}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Generate map-data.json")
    ap.add_argument("db", nargs="?", default=None, help="sqlite path")
    ap.add_argument("--out", default=None, help="output json path")
    args = ap.parse_args(argv)

    db = Path(args.db) if args.db else None
    out = Path(args.out) if args.out else (ROOT / "static" / "map-data.json")
    data = build_map(db)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"{len(data['nodes'])} nodes, {len(data['edges'])} edges -> {out}")


if __name__ == "__main__":
    main()
