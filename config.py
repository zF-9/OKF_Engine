"""OKF-Core configuration loader.

Reads config.yaml (or $OKF_CONFIG) into typed Pydantic models.
Every project using OKF-Core is just: a SQLite file + one of these configs.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

ROOT = Path(__file__).parent


class AppConfig(BaseModel):
    name: str = "OKF Data Assistant"
    tagline: str = "Ask anything about your data."
    language: Literal["en", "bm"] = "en"
    chips: list[str] = Field(default_factory=list)
    hero: str = ""
    placeholder: str = "Ask a question about your data…"
    reveal_default: bool = True


class DbConfig(BaseModel):
    path: str = "data.db"
    label: str = "database"


class SchemaOverlay(BaseModel):
    scope: str = ""
    constant_columns: dict[str, str] = Field(default_factory=dict)
    patterns: str = ""
    rules: str = ""


class MaskPattern(BaseModel):
    name: str
    regex: str


class MaskConfig(BaseModel):
    sensitive_columns: list[str] = Field(default_factory=list)
    value_patterns: list[MaskPattern] = Field(default_factory=list)
    token: str = "[REDACTED]"


class IdentityConfig(BaseModel):
    table: str = "staff"
    id_column: str = "id"
    name_column: str = "name"
    id_typo_repair: bool = False
    extra_columns: str = ""
    synonyms: list[str] = Field(default_factory=list)


class TrendMetric(BaseModel):
    table: str
    column: str
    agg: str = "AVG"
    unit: str = ""
    join: str = ""


class RecordSection(BaseModel):
    title: str
    sql: str
    columns: list[str] = Field(default_factory=list)


class KgOp(BaseModel):
    name: str
    kind: Literal["record", "trend", "orgchart", "cohort", "query"]
    trigger: list[str] = Field(default_factory=list)
    # record
    sections: list[RecordSection] = Field(default_factory=list)
    # trend
    metrics: dict[str, TrendMetric] = Field(default_factory=dict)
    # orgchart
    hierarchy: list[str] = Field(default_factory=list)
    # cohort
    group_table: str = ""
    group_key: str = ""
    member_key: str = ""
    # query
    sql: str = ""
    render: Literal["table", "chart", "network"] = "table"


class KgEntity(BaseModel):
    kind: str
    table: str
    key: str
    label: str = ""
    attrs: list[str] = Field(default_factory=list)


class KgEdge(BaseModel):
    src: str
    dst: str
    kind: str = "REL"
    join: str = ""


class KgConfig(BaseModel):
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    ops: list[KgOp] = Field(default_factory=list)
    entities: list[KgEntity] = Field(default_factory=list)
    edges: list[KgEdge] = Field(default_factory=list)


class MapDomain(BaseModel):
    match: str = ""
    domain: str = "Misc"


class MapConfig(BaseModel):
    domains: list[MapDomain] = Field(default_factory=list)
    title: str = "Knowledge Map"


class OllamaConfig(BaseModel):
    sql_model: str = "qwen3.5:9b"
    answer_model: str = "pekeliling_talkbot:v1.3"
    url: str = "http://localhost:11434"
    keep_alive: str = "1h"


class Config(BaseModel):
    model_config = {"protected_namespaces": (), "populate_by_name": True}

    app: AppConfig = Field(default_factory=AppConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    # yaml key is `schema`; python attr is schema_ to dodge BaseModel.schema
    schema_: SchemaOverlay = Field(default_factory=SchemaOverlay,
                                   alias="schema")
    mask: MaskConfig = Field(default_factory=MaskConfig)
    kg: KgConfig = Field(default_factory=KgConfig)
    map: MapConfig = Field(default_factory=MapConfig)
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)

    @property
    def db_path(self) -> Path:
        p = Path(self.db.path)
        if p.is_absolute():
            return p
        # try cwd first (typical: run from project root), then the
        # config file's directory, then the OKF-Core root
        for base in (Path.cwd(), _config_dir, ROOT):
            if base is None:
                continue
            cand = base / p
            if cand.exists():
                return cand
        return (Path.cwd() / p)


_config_dir: Path | None = None


def load_config(path: str | Path | None = None) -> Config:
    global _config_dir
    cfg_path = Path(path or os.environ.get("OKF_CONFIG") or (ROOT / "config.yaml"))
    if not cfg_path.is_absolute():
        cfg_path = Path.cwd() / cfg_path
    if not cfg_path.exists():
        example = ROOT / "config.example.yaml"
        if example.exists():
            cfg_path = example
        else:
            raise FileNotFoundError(f"config not found: {cfg_path}")
    _config_dir = cfg_path.parent
    raw: dict[str, Any] = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return Config(**raw)


def public_config(cfg: Config) -> dict:
    """What the web UI needs from /api/config."""
    return {
        "name": cfg.app.name,
        "tagline": cfg.app.tagline,
        "language": cfg.app.language,
        "chips": cfg.app.chips,
        "hero": cfg.app.hero or cfg.app.tagline,
        "placeholder": cfg.app.placeholder,
        "reveal_default": cfg.app.reveal_default,
        "mask_token": cfg.mask.token,
        "db_label": cfg.db.label,
        "map_title": cfg.map.title,
        "kg_ops": [
            {"name": op.name, "kind": op.kind, "trigger": op.trigger}
            for op in cfg.kg.ops
        ],
        "sql_model": cfg.ollama.sql_model,
        "answer_model": cfg.ollama.answer_model,
    }
