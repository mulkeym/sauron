"""Complete, typed admin settings catalog and durable partial updates."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import get_args, get_origin, Literal

from src.branding import brand, branded
from src.config import (DIAGRAM_LINK_FIELDS, FOLLOW_ENVIRONMENT, ONLY_CHOSEN, Settings, chosen_in_panel, diagram_environment_values,
                        link_settings_without_panel, settings)

SETTINGS_PATH = Path("data/settings.json")
SECRET_FIELDS = {"admin_password", "api_keys", "vllm_api_key", "embedding_api_key", "rerank_api_key", "jwt_secret_key",
                 "mcp_openwebui_jwt_secret", "source_download_jwt_secret", "figure_link_signing_secret", "sharepoint_client_secret", "registered_databases", "database_url"}
# The stored vectors depend on these, so Sauron takes them over when nothing works with the earlier model any more.
EMBEDDING_FIELDS = {"embedding_mode", "embedding_model_name", "embedding_api_url", "embedding_api_key",
                    "embedding_query_prefix", "embedding_passage_prefix", "embedding_max_chars"}
# Where the data is. Another place would be an empty one, so this is decided where Sauron is installed.
PLACES = {"database_url", "lancedb_path", "lancedb_table_name", "tabular_duckdb_path"}
MEASURED = {"embedding_dimension"}  # Sauron asks the embedding model at every start
PREFIXES = {"embedding_query_prefix", "embedding_passage_prefix"}  # a space at their end counts


SHORT = {name.lower(): name for name in ("API", "DPI", "DuckDB", "EMF", "HTTP", "ID", "JWT", "KG", "LanceDB", "LDAP", "LLM", "MB", "MCP", "OCR",
                                              "PRF", "SharePoint", "SQL", "SSL", "TTL", "URL", "Visio", "vLLM")} | {"openwebui": "Open WebUI"}


def _label(name: str) -> str:
    """The name of a setting as people read it."""
    words = [SHORT.get(word, word) for word in name.split("_")]
    return " ".join([words[0] if words[0] in SHORT.values() else words[0].capitalize(), *words[1:]])


def _saved() -> dict:
    try:
        return chosen_in_panel(json.loads(SETTINGS_PATH.read_text()))
    except (OSError, ValueError):
        return {}


def configured_values():
    """What is saved, also if Sauron is still changing to it, and what is in force for everything else."""
    saved = _saved()
    return settings.model_dump() | {name: saved[name] for name in EMBEDDING_FIELDS | FOLLOW_ENVIRONMENT if name in saved}


def newer_embedding() -> dict:
    """The saved settings for the embedding model that aren't in force yet."""
    saved = _saved()
    return {name: saved[name] for name in EMBEDDING_FIELDS if name in saved and saved[name] != getattr(settings, name)}


def take_over_embedding() -> bool:
    newer = newer_embedding()
    for name, value in newer.items():
        setattr(settings, name, value)
    return bool(newer)


def prepare_update(form):
    def optional(name):
        if name not in form:
            return None
        return form.getlist(name)[-1] if hasattr(form, "getlist") else form[name]
    before = configured_values()
    values = dict(before)
    kept = set() if "keep_blank" not in form else set(form.getlist("keep_blank") if hasattr(form, "getlist") else [form["keep_blank"]])
    fields = Settings.model_fields
    for name in fields:
        if name not in form or name in MEASURED | PLACES:
            continue
        raw = str(optional(name))
        raw = raw if name in PREFIXES and raw.strip() else raw.strip()
        if not raw:
            if name in {"admin_username", "admin_password", "api_keys", "vllm_base_url", "vllm_model_name", "embedding_mode", "embedding_api_url", "embedding_model_name"}:
                continue
            if name in SECRET_FIELDS and (name in kept or optional("keep_blank_secrets") == "true"):
                continue
            if fields[name].annotation in (int, float, bool):
                continue
        values[name] = raw
    for name in SECRET_FIELDS - {"admin_password", "jwt_secret_key"} - PLACES:
        if optional("clear_" + name) == "true":
            values[name] = ""
    if before["embedding_mode"] == "api" and values["embedding_mode"] == "local":
        # What was entered for the other server doesn't count for the model in Sauron.
        for name in ("embedding_model_name", "embedding_max_chars", *PREFIXES):
            values[name] = fields[name].default
    # Validation happens before any live value or persisted file changes.
    validated = Settings.model_validate(values)
    if validated.rerank_mode == "api":
        for name, what in (("rerank_api_url", "address"), ("rerank_api_model", "model")):
            if not getattr(validated, name):
                raise ValueError(f"Not saved. Enter the {what} of the reranker, or choose the one in {brand}.")
    if validated.chunk_overlap >= validated.chunk_size:
        raise ValueError("Chunk overlap must be smaller than chunk size.")
    if validated.kg_chunk_overlap_token_size >= validated.kg_chunk_token_size:
        raise ValueError("Not saved. The overlap of pieces for the knowledge graph must be smaller than a piece.")
    if validated.mcp_path != before["mcp_path"] and not re.fullmatch(r"(/[\w.~-]+)+", validated.mcp_path):
        raise ValueError("Not saved. The path of the interface for agents has to look like /mcp.")
    if validated.entity_merge_review_threshold > validated.entity_merge_auto_threshold:
        raise ValueError("Entity review threshold must not exceed auto-merge threshold.")
    return validated.model_dump()


def apply_live(values):
    started = {name: value for name, value in link_settings_without_panel().items() if not values[name]}
    effective = Settings.model_validate({**values, **started}).model_dump()
    for name, value in effective.items():
        if name not in EMBEDDING_FIELDS:
            setattr(settings, name, value)


def persist_settings(values):
    """Save what was changed in the control panel, now or before. Call it before apply_live: it compares with what is in force.

    Everything else follows the environment, and secrets from there never get into the file."""
    chosen, before = _saved(), configured_values()
    values = {name: value for name, value in values.items()
              if (name in chosen or value != before[name]) and (value or name not in FOLLOW_ENVIRONMENT)} | {ONLY_CHOSEN: True}
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=SETTINGS_PATH.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(values, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, SETTINGS_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def settings_catalog():
    values = configured_values()
    environment = diagram_environment_values()
    groups = {}
    for name, info in Settings.model_fields.items():
        if name in MEASURED:
            continue
        group = ("Inline diagrams" if name in DIAGRAM_LINK_FIELDS
                 else "Branding" if name.startswith("brand_")
                 else "Chat widgets" if name.startswith("widget") or name == "trusted_proxies"
                 else "Original document downloads" if name.startswith("source_")
                 else "Technical answers" if name.startswith(("revision_selection_", "technical_", "procedure_retrieval_", "troubleshooting_retrieval_"))
                 else "Models and embeddings" if name.startswith(("vllm_", "embedding_", "llm_", "rerank_"))
                 else "Retrieval and answers" if name.startswith(("query_cache_", "answer_", "feedback_", "prf_", "strategy_", "sql_", "map_"))
                 else "Document processing" if name.startswith(("extraction_", "figure_", "visio_", "emf_", "kg_", "chunk_", "metadata_", "entity_"))
                 else "System, access and integrations")
        choices = list(get_args(info.annotation)) if get_origin(info.annotation) is Literal else []
        limits = {key: getattr(m, key) for m in info.metadata
                  for key in ("ge", "le") if hasattr(m, key)}
        groups.setdefault(group, []).append({
            "name": name, "label": branded(info.title or _label(name)),
            # What these two are there for needs Sauron's own name.
            "description": (info.description or "") if name.startswith("brand_") else branded(info.description or ""),
            "value": "" if name in SECRET_FIELDS else values[name],
            "secret": name in SECRET_FIELDS,
            "configured": bool(values[name]) if name in SECRET_FIELDS else False,
            "in_environment": name in environment,
            "environment_value": "" if name in SECRET_FIELDS else environment.get(name, ""),
            "kind": "boolean" if info.annotation is bool else "number" if info.annotation in (int, float) else "text",
            "step": "1" if info.annotation is int else "any", "choices": choices,
            "minimum": limits.get("ge"), "maximum": limits.get("le"),
            "fixed": name in PLACES,
            "pending": name in EMBEDDING_FIELDS and values[name] != getattr(settings, name),
        })
    return groups
