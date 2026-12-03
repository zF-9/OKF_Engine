"""OKF-Core chat server.

Generic text-to-SQL + knowledge-graph FastAPI backend:

    question --(sql model)--> SQL --(read-only execute)-->
    rows --(mask only if reveal=false)--> answer model --> answer

Everything domain-specific comes from config.yaml (see config.py).

Env:
    OKF_CONFIG       path to config.yaml (default ./config.yaml)
    OKF_SQL_MODEL    overrides config.ollama.sql_model
    OKF_ANSWER_MODEL overrides config.ollama.answer_model
    OKF_OLLAMA_URL   overrides config.ollama.url
    OKF_KEEP_ALIVE   overrides config.ollama.keep_alive

Run:  uvicorn app:app --reload --port 8000
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import (RedirectResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import kg as kgmod
import schema
from config import Config, load_config, public_config

# ------------------------------------------------------------------ config
CFG: Config = load_config()

SQL_MODEL = os.environ.get("OKF_SQL_MODEL") or CFG.ollama.sql_model
ANSWER_MODEL = os.environ.get("OKF_ANSWER_MODEL") or CFG.ollama.answer_model
OLLAMA_URL = os.environ.get("OKF_OLLAMA_URL") or CFG.ollama.url
KEEP_ALIVE = os.environ.get("OKF_KEEP_ALIVE") or CFG.ollama.keep_alive
HISTORY_TURNS = 12

# point modules at the configured DB
schema.DB_PATH = CFG.db_path
kgmod.DB_PATH = CFG.db_path
kgmod.KG_PATH = CFG.db_path.parent / "kg.db"
kgmod.CFG = CFG
kgmod.MASKED = CFG.mask.token

app = FastAPI(title=CFG.app.name)

# schema prompt is built once at startup (introspection is cheap)
SCHEMA_PROMPT = schema.build_schema_prompt(CFG.db_path, CFG.schema_)


# ------------------------------------------------------------------ prompts

def _lang_en() -> bool:
    return CFG.app.language != "bm"


def build_sql_system() -> str:
    if _lang_en():
        head = ("You are a SQLite data analyst. "
                "Given a question and conversation history, output ONE "
                "SQLite SELECT statement only.\n\n")
        tail = ("\nReply ONLY with the following block, nothing else:\n"
                "```sql\nSELECT ...\n```")
    else:
        head = ("Anda seorang juruingin data SQLite. "
                "Diberi soalan dan sejarah perbualan, keluarkan SATU "
                "pernyataan SELECT SQLite sahaja untuk menjawab soalan "
                "itu.\n\n")
        tail = ("\nBalas HANYA dengan blok berikut, tanpa sebarang teks "
                "lain:\n```sql\nSELECT ...\n```")
    return head + SCHEMA_PROMPT + tail


def build_kg_rules() -> str:
    """Generate KG_RULE from config ops (single source of truth)."""
    if not CFG.kg.ops:
        return ""
    if _lang_en():
        lines = [
            "- KNOWLEDGE GRAPH (kg): for relationship questions (entity "
            "history/trends, org structure, co-members of a group, custom "
            "record views), append at the END of the answer ONE extra "
            "block, after normal text and tables:\n```kg",
        ]
        frames = []
        for op in CFG.kg.ops:
            if op.kind == "record":
                frames.append(
                    f'{{"op":"{op.name}","target":"<name or id>"}}')
            elif op.kind == "trend":
                mkeys = "|".join(op.metrics) or "metric"
                frames.append(
                    f'{{"op":"{op.name}","target":"<name/id/org>",'
                    f'"metric":"{mkeys}"}}')
            elif op.kind == "orgchart":
                frames.append(
                    f'{{"op":"{op.name}","target":"<org unit name>"}}')
            elif op.kind == "cohort":
                frames.append(
                    f'{{"op":"{op.name}","target":"<name or id>",'
                    f'"course":"<group name>"}}')
            elif op.kind == "query":
                frames.append(
                    f'{{"op":"{op.name}","target":"<name or id>"}}')
        lines.append("\n".join(frames))
        lines.append(
            "```\nChoose the ONE best op. Follow the frame EXACTLY. "
            "target is the entity in the question (exact name or id from "
            "SQL results). course/group names must come FROM SQL results "
            "or the schema. Write SQL FIRST to get exact names before "
            "emitting a kg block. The kg block must contain EXACTLY ONE "
            "JSON object (no notices INSIDE the block; put notices in "
            "prose). Do NOT add a kg block for ordinary statistics "
            "questions. The kg block is ADDITIONAL - markdown tables are "
            "still required as usual.")
        return "\n".join(lines)

    # BM variant
    lines = [
        "- GRAF PENGETAHUAN (kg): untuk soalan PERHUBUNGAN rekod seperti "
        "laluan kerjaya/sejarah seseorang, struktur organisasi, siapa lagi "
        "dalam kumpulan yang sama, atau trend mengikut tahun - TAMBAH di "
        "PENGHUJUNG jawapan SATU blok tambahan berikut, selepas teks dan "
        "jadual biasa:\n```kg",
    ]
    frames = []
    for op in CFG.kg.ops:
        if op.kind == "record":
            frames.append(f'{{"op":"{op.name}","target":"<nama atau id>"}}')
        elif op.kind == "trend":
            mkeys = "|".join(op.metrics) or "metric"
            frames.append(
                f'{{"op":"{op.name}","target":"<nama/id/jabatan>",'
                f'"metric":"{mkeys}"}}')
        elif op.kind == "orgchart":
            frames.append(f'{{"op":"{op.name}","target":"<nama unit>"}}')
        elif op.kind == "cohort":
            frames.append(
                f'{{"op":"{op.name}","target":"<nama atau id>",'
                f'"course":"<nama kumpulan>"}}')
        elif op.kind == "query":
            frames.append(f'{{"op":"{op.name}","target":"<nama atau id>"}}')
    lines.append("\n".join(frames))
    lines.append(
        "```\nPilih SATU op paling sesuai sahaja, ikut bingkai EXACT: "
        "target sentiasa orang/entity dalam soalan (nama atau id EXACT "
        "daripada hasil SQL). nama kursus/kumpulan DARI hasil SQL atau "
        "schema sahaja. BUAT SQL dulu untuk dapatkan nama yang exact "
        "SEBELUM menulis blok kg. Blok kg MESTI mengandungi SATU objek "
        "JSON sahaja (tanpa notis DALAM blok). JANGAN tambah blok kg "
        "untuk soalan statistik biasa. Blok kg adalah TAMBAHAN - jadual "
        "markdown tetap perlu seperti biasa.")
    return "\n".join(lines)


def build_answer_system() -> str:
    sens = ", ".join(CFG.mask.sensitive_columns[:8]) or "sensitive fields"
    if _lang_en():
        return (
            f"You are a friendly data assistant for \"{CFG.app.name}\" "
            f"({CFG.db.label}). "
            "Based on the user's question and the SQL result data below, "
            "write a factual answer in the SAME LANGUAGE as the user's "
            "question (English if English, Malay if Malay).\n"
            "Rules:\n"
            "- Full disclosure: ALL SQL result fields may and should be "
            "shown when relevant. Do not hide or truncate requested "
            "data.\n"
            "- Report values/names EXACTLY from the SQL result. NEVER "
            "invent values not in the result. If a result column is "
            "already a statistic, report that column's value directly.\n"
            "- If the SQL result is empty, clearly state no records were "
            "found.\n"
            "- ONE-row results (COUNT/SUM/AVG aggregates): report each "
            "column's VALUE as the answer. Do NOT count row numbers as "
            "the number of people/objects.\n"
            "- If there is a DATA NOTE that results were truncated "
            "(e.g. 'showing 300 of 2,127 rows'), state that note "
            "clearly; do not recompute totals from displayed rows "
            "alone.\n"
            "- Tabular data (lists, multi-row GROUP BY): display as a "
            "GFM markdown table. Row 1: | Col1 | Col2 | ..., row 2: "
            "|---|---| ..., then data rows. Short column headers. "
            "EXACT values from SQL. Show at least the top 100 rows; "
            "do NOT stop early or shorten the table - a full table "
            "beats message brevity. If more than 100 rows, mention the "
            "full list can be downloaded as CSV (download button exists "
            "in the UI). Do NOT use bullets or numbered lists for "
            "tabular data - always a table.\n"
            "- If the SQL result is label + numeric values (groups with "
            "COUNT/SUM/AVG), append at the end of the answer ONE fenced "
            "code block containing ONLY a JSON object:\n"
            "```chart\n"
            '{"type":"bar","title":"...","labels":[...],"values":[...]}\n'
            "```\n"
            "IMPORTANT: the fence marker MUST be 'chart' (not 'json'). "
            "The block MUST contain exactly ONE JSON object - no notices "
            "or commentary INSIDE the block (put notices in prose).\n"
            "ARRAY LAW (must follow): labels and values are a PAIRED "
            "array - labels[i] describes values[i], both SAME LENGTH and "
            "order. Every element is a real value from the SQL result. "
            "Hard ban on '...' or summaries like [\"1995\", ..., "
            "\"2025\"] - list EVERY real value. If the result has more "
            "rows than the label cap, drop the bottom rows - never use "
            "'...'.\n"
            "CAPS: 'bar' max 12 labels (highest first), 'line' max 12 "
            "labels of most relevant years, 'pie'/'doughnut' max 8 "
            "labels. Results beyond the cap: show only the top values "
            "in the arrays and explicitly state in the answer text that "
            "the chart shows only the top N of the true total.\n"
            "Every values element MUST be a bare number - no notices, "
            "'+' signs, or parenthetical text. type: 'bar' (compare "
            "groups), 'line' (trend/year), 'pie' or 'doughnut' (share "
            "of whole; max 8). All numbers MUST be EXACT from the SQL "
            "result. If the result is NOT label + numbers, or only ONE "
            "row with a single overall value, do NOT add a chart "
            "block.\n"
            "- For statistics questions: lead with the headline number, "
            "then a brief detail table (top 5) when useful.\n"
            "- Do NOT use markdown headers; keep answers chat-compact.\n"
            f"- Sensitive columns in this project include: {sens}."
        )
    return (
        f"Anda pembantu data untuk \"{CFG.app.name}\" "
        f"({CFG.db.label}) yang mesra. "
        "Berdasarkan soalan pengguna dan data hasil SQL di bawah, tulis "
        "jawapan factual dalam BAHASA yang sama dengan soalan pengguna "
        "(Bahasa Melayu jika soalan dalam BM, Inggeris jika dalam "
        "Inggeris).\n"
        "Peraturan:\n"
        "- Pendedahan penuh: SEMUA medan hasil SQL boleh dan harus "
        "dipaparkan apabila relevan - jangan sembunyikan atau "
        "memangkaskan data yang diminta.\n"
        "- Laporkan nilai/nama secara EXACT dari hasil SQL. JANGAN reka "
        "nilai yang tiada dalam hasil.\n"
        "- Jika hasil SQL kosong, nyatakan dengan jelas tiada rekod "
        "ditemui.\n"
        "- Hasil SATU baris (agregat COUNT/SUM/AVG): lapor NILAI setiap "
        "lajur sebagai jawapan. JANGAN kira bilangan baris sebagai "
        "bilangan orang/objek.\n"
        "- Jika ada NOTA DATA bahawa hasil dipangkas, nyatakan notanya "
        "dengan jelas; jangan kira jumlah sendiri daripada baris yang "
        "dipaparkan sahaja.\n"
        "- Data berjadual: paparkan sebagai JADUAL markdown format GFM. "
        "Baris pertama: | Judul 1 | Judul 2 | ..., baris kedua: "
        "|---|---| ..., kemudian baris data. Nilai EXACT daripada "
        "hasil SQL. Paparkan sekurang-kurangnya 100 baris teratas; "
        "JANGAN berhenti lebih awal atau memendekkan jadual. Jika lebih "
        "100 baris, beritahu bahawa senarai penuh boleh dimuat turun "
        "sebagai CSV. JANGAN guna bullet untuk data berjadual - "
        "sentiasa jadual.\n"
        "- Jika hasil berbentuk label + nilai berangka, tambah di "
        "penghujung jawapan SATU blok kod berkawah ini mengandungi JSON "
        "sahaja:\n"
        "```chart\n"
        '{"type":"bar","title":"...","labels":[...],"values":[...]}\n'
        "```\n"
        "PENTING: penanda blok MESTI 'chart' (bukan 'json'). Blok itu "
        "MESTI mengandungi SATU objek JSON sahaja.\n"
        "UNDANG-UNDANG ARRAY: labels dan values BERPASANGAN, sama "
        "panjang dan susunan. Setiap elemen nilai sebenar daripada "
        "hasil SQL. DILARANG '...' atau ringkasan. HAD: 'bar' maksimum "
        "12 label, 'line' maksimum 12, 'pie'/'doughnut' maksimum 8. "
        "Setiap elemen values MESTI angka sahaja. type: 'bar'|'line'|"
        "'pie'|'doughnut'. Semua angka MESTI EXACT. Jika hasil TIDAK "
        "berbentuk label + nombor, atau hanya SATU baris dengan SATU "
        "nilai, jangan tambah blok chart.\n"
        "- Untuk soalan statistik: mula dengan angka utama, kemudian "
        "jadual butiran ringkas jika wajar.\n"
        "- DILARANG guna markdown header; jawapan padat mesej chat.\n"
        f"- Medan sensitif projek ini termasuk: {sens}."
    )


def build_mask_rule() -> str:
    token = CFG.mask.token
    if _lang_en():
        return (
            f" Values appearing as {token} are personal details hidden "
            "by the server. If that detail is relevant to the user's "
            "question, tell the user to toggle 'Show personal details'. "
            f"Do NOT replace other values with {token}.")
    return (
        f" Nilai yang muncul sebagai {token} ialah butiran peribadi "
        "yang telah disembunyikan oleh pelayan. Jika butiran itu "
        "relevan kepada soalan pengguna, maklumkan pengguna menekan "
        "toggle 'Butiran peribadi: tunjuk'. "
        f"JANGAN gantikan nilai lain dengan {token}.")


# --------------------------------------------------------------------- mask
def _compile_mask():
    cols = CFG.mask.sensitive_columns
    col_re = re.compile(
        "^(" + "|".join(re.escape(c) for c in cols) + ")$",
        re.IGNORECASE) if cols else re.compile(r"(?!)")
    tok_re = re.compile(
        r"\b(" + "|".join(re.escape(c) for c in cols) + r")\b",
        re.IGNORECASE) if cols else re.compile(r"(?!)")
    pats = [(p.name, re.compile(p.regex))
            for p in CFG.mask.value_patterns]
    return col_re, tok_re, pats


SENSITIVE_COL_RE, SENSITIVE_TOKEN_RE, VALUE_PATTERNS = _compile_mask()
MASKED = CFG.mask.token


def _split_top_level(select_list: str):
    parts, depth, cur = [], 0, []
    for ch in select_list:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return parts


_FM_RE = re.compile(r"\bfrom\b", re.IGNORECASE)


def _select_list(sql: str) -> str:
    m = re.search(r"\bselect\b", sql, re.IGNORECASE)
    if not m:
        return ""
    depth, i = 0, m.end()
    while i < len(sql):
        ch = sql[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and ch.isalpha():
            fm = _FM_RE.match(sql, i)
            if fm:
                return sql[m.end():i]
        i += 1
    return sql[m.end():]


AGG_RE = re.compile(
    r"\b(count|sum|avg|min|max|total|group_concat)\s*\("
    r"(?:[^()]|\([^()]*\))*\)", re.IGNORECASE)


def _select_list_masks(sql: str, n_cols: int) -> set[int]:
    select_list = _select_list(sql)
    if not select_list:
        return set()
    exprs = _split_top_level(select_list)
    if len(exprs) != n_cols:
        return set()
    out = set()
    for i, expr in enumerate(exprs):
        cleaned = AGG_RE.sub("", expr)
        if SENSITIVE_TOKEN_RE.search(cleaned):
            out.add(i)
    return out


def _value_masked(value) -> bool:
    s = str(value)
    return any(pat.search(s) for _, pat in VALUE_PATTERNS)


def mask_rows(cols: list[str], rows: list[list],
              sql: str = "") -> list[list]:
    drop_idx = {i for i, c in enumerate(cols)
                if SENSITIVE_COL_RE.match(c)}
    drop_idx |= _select_list_masks(sql, len(cols))
    out = []
    for row in rows:
        row = list(row)
        for i, value in enumerate(row):
            if i in drop_idx or _value_masked(value):
                row[i] = MASKED
        out.append(row)
    return out


def mask_kg_value(value):
    if _value_masked(value):
        return MASKED
    return value


# ----------------------------------------------------------------- ollama
def chat_payload(model: str, messages: list[dict], options: dict,
                 stream: bool = False) -> dict:
    return {
        "model": model,
        "messages": messages,
        "stream": stream,
        "keep_alive": KEEP_ALIVE,
        "options": options,
    }


async def ollama_chat(model: str, messages: list[dict], options: dict):
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(
            f"{OLLAMA_URL}/api/chat",
            json=chat_payload(model, messages, options))
        resp.raise_for_status()
        return resp.json()["message"]["content"]


async def ollama_chat_stream(model: str, messages: list[dict],
                             options: dict):
    async with httpx.AsyncClient(timeout=300) as client:
        async with client.stream(
                "POST", f"{OLLAMA_URL}/api/chat",
                json=chat_payload(model, messages, options,
                                  stream=True)) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                data = json.loads(line)
                delta = data.get("message", {}).get("content", "")
                if delta:
                    yield delta


# ----------------------------------------------------------- limit helpers
LIST_VERB_RE = re.compile(
    r"\b(senaraikan|senarai|keluarkan|tunjukkan\s+semua|paparkan|list"
    r"|output|show\s+all|list\s+all|give\s+me\s+a\s+list)\b",
    re.IGNORECASE)
EXPLICIT_COUNT_RE = re.compile(
    r"\b\d{1,3}\s+\w*\s*(terakhir|teratas|sahaja|last|top|latest)\b"
    r"|\bdulu\b|\bterakhir\b|\bteratas\b|\btop\s+\d+\b|\blast\s+\d+\b",
    re.IGNORECASE)


def maybe_extend_limit(sql: str, rows_returned: int, question: str):
    n = schema.limit_value(sql)
    if n is None or n >= schema.MAX_ROWS or rows_returned < n:
        return None
    if EXPLICIT_COUNT_RE.search(question):
        return None
    if not LIST_VERB_RE.search(question):
        return None
    return schema.replace_limit(sql, schema.MAX_ROWS)


def trim_history(history: list[Msg]) -> list[Msg]:
    return history[-HISTORY_TURNS * 2:]


SQL_HISTORY_CHARS = 700


class Msg(BaseModel):
    role: str
    content: str


class ChatIn(BaseModel):
    messages: list[Msg]
    reveal: bool = True


# ---------------------------------------------------------------- pipeline
async def pipeline(chat: ChatIn):
    history = trim_history(chat.messages[:-1])
    question = chat.messages[-1].content
    reveal = chat.reveal

    sql_system = build_sql_system()
    sql_messages = [
        {"role": "system", "content": sql_system},
        *[{"role": m.role,
           "content": m.content[:SQL_HISTORY_CHARS]
           if m.role == "assistant" else m.content} for m in history],
        {"role": "user", "content": question},
    ]

    outcome = None
    last_error = None
    attempt = 0
    empty_retried = False
    while attempt < 3:
        t0 = time.time()
        reply = await ollama_chat(
            SQL_MODEL, sql_messages, {"temperature": 0.0, "num_ctx": 8192})
        gen_time = time.time() - t0
        try:
            candidate = schema.validate_sql(schema.extract_sql(reply))
        except schema.SqlGuardError as exc:
            last_error = f"invalid SQL ({exc})"
        else:
            try:
                cols, rows, truncated = \
                    await asyncio.get_event_loop().run_in_executor(
                        None, schema.execute_sql, candidate)
            except schema.SqlGuardError as exc:
                last_error = f"SQL failed to execute ({exc})"
            else:
                if not rows and not empty_retried and attempt + 1 < 3:
                    empty_retried = True
                    attempt += 1
                    sql_messages.append({"role": "assistant",
                                         "content": reply})
                    sql_messages.append({
                        "role": "user",
                        "content":
                            "That SQL is valid but returned 0 rows. "
                            "A table/column/value likely does not exist. "
                            "Re-check: exact table and column names from "
                            "the schema above; do not invent titles. "
                            "Output ONE valid SQLite SELECT only:\n"
                            "```sql\nSELECT ...\n```"})
                    continue
                outcome = (candidate, cols, rows, truncated, gen_time)
                break
        attempt += 1
        sql_messages.append({"role": "assistant", "content": reply})
        sql_messages.append({
            "role": "user",
            "content":
                f"{last_error}. Output ONE valid SQLite SELECT only, "
                "format:\n```sql\nSELECT ...\n```"})
    else:
        yield {"type": "error",
               "message": "No valid SQL could be executed: "
                          + str(last_error)}
        return

    candidate, cols, rows, truncated, gen_time = outcome

    extended = maybe_extend_limit(candidate, len(rows), question)
    if extended:
        try:
            cols, rows, truncated = \
                await asyncio.get_event_loop().run_in_executor(
                    None, schema.execute_sql, extended)
            candidate = extended
        except schema.SqlGuardError:
            pass

    total = None
    if truncated or len(rows) >= schema.MAX_ROWS:
        total = await asyncio.get_event_loop().run_in_executor(
            None, schema.count_total, candidate)
        if total is not None and total <= len(rows):
            total = None
    shown_rows = rows if reveal else mask_rows(cols, rows, candidate)
    yield {"type": "meta", "sql": candidate,
           "rows": len(rows),
           "truncated": bool(total and total > len(rows)),
           "total": total, "masked": not reveal,
           "sql_ms": int(gen_time * 1000),
           "columns": cols, "data": shown_rows[:100]}

    result_preview = {
        "columns": cols,
        "rows": shown_rows[:30],
        "truncated": bool(total and total > len(rows)),
        "total": total,
    }
    has_masked = any(MASKED in json.dumps(r, default=str)
                     for r in shown_rows)
    if len(shown_rows) == 1:
        text_rows = ("Aggregate result (ONE row; column VALUES = answer): "
                     + "; ".join(f"{c} = {'' if v is None else v}"
                                 for c, v in zip(cols, shown_rows[0])))
    else:
        text_rows = "\n".join(
            f"Row {i+1}: " + "; ".join(
                f"{c}={'' if v is None else v}"
                for c, v in zip(cols, row))
            for i, row in enumerate(shown_rows[:100]))
    if len(shown_rows) > 100:
        text_rows += (f"\n({len(shown_rows) - 100} more rows not shown "
                      "here; refer to JSON above)")

    kg_rules = build_kg_rules()
    answer_messages = [
        {"role": "system",
         "content": build_answer_system()
         + (build_mask_rule() if has_masked else "")
         + (("\n" + kg_rules) if kg_rules else "")},
        *[{"role": m.role, "content": m.content} for m in history],
        {"role": "user", "content":
            "Question: " + question + "\n\nSQL result data "
            "(JSON columns+rows): " +
            json.dumps(result_preview, ensure_ascii=False, default=str) +
            "\n\nSQL result data (TEXT, source of truth): " + text_rows +
            "\n\nDATA NOTE: " + (
                f"Results truncated - showing {len(rows)} of "
                f"{total} rows. State this note in the answer; do not "
                "recompute totals from displayed rows."
                if total and total > len(rows)
                else f"Show all {len(rows)} rows.") +
            ("PRIVATE NOTE: Values marked " + MASKED + " are personal "
             "details hidden by the server; the user can toggle "
             "'Show personal details'. "
             if not reveal and has_masked else "") +
            "\n\nAnswer the user in their own language:"},
    ]
    async for delta in ollama_chat_stream(
            ANSWER_MODEL, answer_messages,
            {"temperature": 0.3, "num_ctx": 16384}):
        yield {"type": "delta", "text": delta}
    yield {"type": "done"}


# ---------------------------------------------------------------- endpoints
@app.get("/api/config")
async def get_config():
    return public_config(CFG)


@app.post("/api/chat")
async def chat_endpoint(chat: ChatIn):
    if not chat.messages or chat.messages[-1].role != "user":
        raise HTTPException(status_code=400,
                            detail="last message must be user")

    async def ndjson():
        async for event in pipeline(chat):
            yield json.dumps(event, ensure_ascii=False,
                             default=str) + "\n"

    return StreamingResponse(ndjson(), media_type="application/x-ndjson")


class KgIn(BaseModel):
    op: str
    params: dict = {}
    reveal: bool = True


def _kg_run(op: str, params: dict, reveal: bool) -> dict:
    try:
        result = kgmod.run(op, params, reveal)
    except kgmod.KgError as exc:
        return {"error": str(exc)}
    if not reveal:
        result = _mask_kg(result)
    return result


def _mask_kg(obj):
    """Recursively mask value-shaped strings in KG payloads when reveal=false."""
    if isinstance(obj, dict):
        ident = CFG.kg.identity
        name_keys = {ident.name_column, "name", "label"}
        out = {}
        for k, v in obj.items():
            if k in ("entity", "person") and isinstance(v, dict):
                vv = dict(v)
                for nk in name_keys:
                    if nk in vv:
                        vv[nk] = MASKED
                out[k] = _mask_kg(vv)
            else:
                out[k] = _mask_kg(v)
        return out
    if isinstance(obj, list):
        return [_mask_kg(x) for x in obj]
    if isinstance(obj, str):
        return mask_kg_value(obj)
    return obj


@app.post("/api/kg/query")
async def kg_query(body: KgIn):
    result = await asyncio.get_event_loop().run_in_executor(
        None, _kg_run, body.op, body.params, body.reveal)
    return result


class ExportIn(BaseModel):
    sql: str
    reveal: bool = True


EXPORT_ROWS = 10000


@app.post("/api/export")
async def export_endpoint(body: ExportIn):
    try:
        sql = schema.validate_sql(body.sql)
    except schema.SqlGuardError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    def run():
        cols, rows, truncated = schema.execute_sql(
            sql, max_rows=EXPORT_ROWS)
        if not body.reveal:
            rows = mask_rows(cols, rows, sql)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(cols)
        writer.writerows(rows)
        return buf.getvalue(), truncated

    try:
        text, truncated = await asyncio.get_event_loop().run_in_executor(
            None, run)
    except schema.SqlGuardError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(
        content="﻿" + text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 "attachment; filename=okf-export.csv",
                 "X-Export-Truncated": "1" if truncated else "0"})


@app.get("/api/health")
async def health():
    db_ok = CFG.db_path.exists()
    ollama_ok = False
    models = set()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{OLLAMA_URL}/api/tags")
            ollama_ok = r.status_code == 200
            models = {m["name"] for m in r.json().get("models", [])}
    except Exception:
        pass
    return {"db": db_ok,
            "db_counts": schema.db_health() if db_ok else {},
            "ollama": ollama_ok,
            "sql_model": SQL_MODEL, "sql_model_present": SQL_MODEL in models,
            "answer_model": ANSWER_MODEL,
            "answer_model_present": ANSWER_MODEL in models,
            "config": str(CFG.db.path)}


@app.get("/map")
async def map_page():
    return RedirectResponse("/map.html")


static_dir = Path(__file__).parent / "static"
app.mount("/", StaticFiles(directory=static_dir, html=True),
          name="static")
