# OKF-Core

Generic, **config-driven** offline chat assistant over any SQLite database —
text-to-SQL answers, privacy masking, CSV export, knowledge-graph ops
(career-style records, trends, org charts, cohorts), and an auto-generated
schema knowledge-map visualization.

Same workflow and pipeline as [OKF-SM2](../OKF-SM2), but nothing is hardcoded
to a domain: **your DB + one `config.yaml` = a product**.

```
question ──▶ SQL model (Ollama) ──▶ guarded read-only SELECT ──▶ your.sqlite
                                            │
                                            ▼
                          (optional privacy mask) ──▶ answer model
                          ──▶ markdown tables, chart blocks, kg blocks,
                              streamed to the UI
```

## Quick start (demo)

```bash
pip install fastapi "uvicorn[standard]" httpx pydantic pyyaml

# 1. generate the synthetic 100-staff demo DB (same schema as OKF-SM2)
python examples/staff-db/make_demo_db.py

# 2. generate the schema knowledge map
python knowledge_map.py examples/staff-db/demo_staff.db

# 3. run (uses examples/staff-db/config.yaml via OKF_CONFIG)
OKF_CONFIG=examples/staff-db/config.yaml uvicorn app:app --port 8000
```

- Chat UI: <http://localhost:8000/>
- Knowledge map: <http://localhost:8000/map.html>
- Health: <http://localhost:8000/api/health>
- UI config: <http://localhost:8000/api/config>

Requires local [Ollama](https://ollama.com) with:

```bash
ollama pull qwen3.5:9b                 # SQL generation
ollama pull pekeliling_talkbot:v1.3    # prose answers (or set ollama.* in config)
```

## Use your own database

1. Point `db.path` at any SQLite file.
2. Copy `config.example.yaml` → `config.yaml` and edit:

| Section | What it controls |
|---|---|
| `app` | name, tagline, language (`en`/`bm`), example chips, placeholder |
| `db` | SQLite path + display label |
| `schema` | optional overlay on the **auto-generated** schema prompt: scope note, constant columns, few-shot examples, extra rules |
| `mask` | sensitive column names, value-shape regexes (IC/phone/…), mask token |
| `kg.identity` | which table/columns are the entity (`id`, `name`, typo-repair) |
| `kg.ops` | knowledge-graph operations — see below |
| `map` | knowledge-map title + optional domain overrides |
| `ollama` | models, URL, keep-alive |

3. Generate the map and run:

```bash
python knowledge_map.py            # reads config, writes static/map-data.json
OKF_CONFIG=config.yaml uvicorn app:app --port 8000
```

### Schema prompt

`schema.py` introspects the DB (`sqlite_master`, `PRAGMA table_info`,
row counts, low-cardinality enum samples, FK + name-matched join graph) and
builds the SQL-model prompt automatically. Your `schema.*` overlay is
appended (scope, constant-column hints, few-shot queries, rules).

### KG ops (`kg.ops`)

Each op becomes one ` ```kg ` block the answer model may emit, one
`POST /api/kg/query` call, and one UI renderer:

| `kind` | Behaviour | Config fields |
|---|---|---|
| `record` | detail sections for one entity (like SM2 `career`) | `sections: [{title, sql}]` — SQL takes entity id as `?` |
| `trend` | yearly metric series → line chart | `metrics: {name: {table, column, agg, unit}}` |
| `orgchart` | hierarchy tree → network | `hierarchy: [col1, col2, …]` on the identity table |
| `cohort` | co-members of a group → network + tables | `group_table`, `group_key`, `member_key` |
| `query` | arbitrary SQL for one entity | `sql` (takes id as `?`), `render: table\|chart\|network` |

`trigger` phrases power the UI’s one-click **Graph** fallback when the model
skips the kg fence.

### Privacy mask

- Column-name based (`mask.sensitive_columns`) — also catches `expr AS alias`
  in the SELECT list.
- Value-shape based (`mask.value_patterns` regexes) — anywhere in any column.
- Applied server-side before the answer model and CSV export when
  `reveal=false`. Token is configurable (`mask.token`).

### SQL safety (unchanged from OKF-SM2)

Single `SELECT` only, DML/DDL blocklist, read-only URI + `PRAGMA query_only`,
10 s progress-handler timeout, 300-row fetch cap, 10 000-row CSV cap.

## Repository layout

| Path | Purpose |
|---|---|
| `config.py` | Pydantic config loader (`OKF_CONFIG` or `./config.yaml`) |
| `config.example.yaml` | annotated template |
| `schema.py` | introspection + schema-prompt builder + SQL guards |
| `app.py` | FastAPI: `/api/chat`, `/api/kg/query`, `/api/export`, `/api/health`, `/api/config` |
| `kg.py` | config-driven KG op engine (record/trend/orgchart/cohort/query) |
| `kg_etl.py` | optional `kg.db` builder (only if `kg.entities` declared) |
| `knowledge_map.py` | auto-generate `static/map-data.json` from the DB |
| `static/index.html` | chat UI (branding/chips/ops from `/api/config`) |
| `static/map.html` | schema map viewer |
| `examples/staff-db/` | synthetic 100-staff demo DB generator + config |
| `scripts/gen_map.py` | thin CLI wrapper for `knowledge_map.py` |

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `OKF_CONFIG` | `./config.yaml` | path to config |
| `OKF_SQL_MODEL` | config `ollama.sql_model` | override |
| `OKF_ANSWER_MODEL` | config `ollama.answer_model` | override |
| `OKF_OLLAMA_URL` | config `ollama.url` | override |
| `OKF_KEEP_ALIVE` | config `ollama.keep_alive` | override |

## API summary

- `POST /api/chat` — `{messages, reveal}` → NDJSON stream
  (`meta` / `delta` / `done` / `error`); `meta` carries SQL, row counts,
  and the first 100 rows as a deterministic table.
- `POST /api/kg/query` — `{op, params, reveal}` → JSON result.
- `POST /api/export` — `{sql, reveal}` → UTF-8-BOM CSV.
- `GET /api/health` — DB presence + row counts, Ollama/model status.
- `GET /api/config` — public UI config (name, chips, ops, mask token…).

## Adding a new project (checklist)

1. Have a SQLite file (any schema).
2. `cp config.example.yaml config.yaml` and set `db.path`.
3. Fill `schema.scope` (+ optional `patterns` / `rules`).
4. Set `mask.sensitive_columns` / `value_patterns` for your PII.
5. Declare `kg.identity` and the `kg.ops` you want.
6. `python knowledge_map.py && OKF_CONFIG=config.yaml uvicorn app:app`.
7. Optional: `python kg_etl.py` if you declared `kg.entities`/`edges`.
