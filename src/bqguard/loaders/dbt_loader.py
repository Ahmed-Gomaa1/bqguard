"""Loader for dbt projects (manifest.json + compiled SQL + catalog.json)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bqguard.models import MetadataCatalog, QueryTarget, TableMetadata


def _extract_partition_column(config: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract BigQuery partition_by field and granularity from dbt node config."""
    partition_by = config.get("partition_by")
    if isinstance(partition_by, dict):
        field = partition_by.get("field")
        granularity = partition_by.get("granularity") or partition_by.get("data_type")
        return (str(field) if field else None, str(granularity) if granularity else None)
    if isinstance(partition_by, str):
        return (partition_by, None)
    return (None, None)


def _extract_cluster_columns(config: dict[str, Any]) -> list[str]:
    cluster_by = config.get("cluster_by")
    if isinstance(cluster_by, list):
        return [str(c) for c in cluster_by if c]
    if isinstance(cluster_by, str):
        return [cluster_by]
    return []


def _fqn_from_node(node: dict[str, Any]) -> str | None:
    database = node.get("database")
    schema = node.get("schema")
    alias = node.get("alias") or node.get("name")
    parts = [str(p) for p in (database, schema, alias) if p]
    return ".".join(parts) if parts else None


def load_dbt_project(
    dbt_dir: str | Path,
    models_filter: set[str] | None = None,
) -> tuple[list[QueryTarget], MetadataCatalog]:
    """Load compiled SQL models and metadata from a dbt project directory.

    Accepts either the dbt project root (containing `target/`) or the `target/`
    directory directly.
    """
    base = Path(dbt_dir)
    target_dir = base if (base / "manifest.json").exists() else base / "target"
    manifest_path = target_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"dbt manifest.json not found under {target_dir}. Run `dbt compile` first."
        )

    manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    catalog_data: dict[str, Any] = {}
    catalog_path = target_dir / "catalog.json"
    if catalog_path.exists():
        catalog_data = json.loads(catalog_path.read_text(encoding="utf-8"))

    metadata_catalog = MetadataCatalog()
    catalog_nodes: dict[str, Any] = catalog_data.get("nodes", {})
    catalog_sources: dict[str, Any] = catalog_data.get("sources", {})

    # 1. Populate metadata from catalog.json (sizes & row counts)
    for bucket in (catalog_nodes, catalog_sources):
        for _unique_id, entry in bucket.items():
            meta = entry.get("metadata", {})
            fqn = _fqn_from_node(meta)
            if not fqn:
                continue
            stats = entry.get("stats", {})
            num_bytes = stats.get("num_bytes", {}).get("value")
            num_rows = stats.get("num_rows", {}).get("value")
            size_gb = round(float(num_bytes) / (1024**3), 6) if num_bytes is not None else 0.0
            metadata_catalog.add(
                TableMetadata(
                    name=fqn,
                    size_gb=size_gb,
                    row_count=int(num_rows) if num_rows is not None else None,
                )
            )

    # 2. Enrich metadata with partition/cluster configs from manifest sources & nodes
    manifest_sources: dict[str, Any] = manifest.get("sources", {})
    for _uid, src in manifest_sources.items():
        fqn = _fqn_from_node(
            {
                "database": src.get("database"),
                "schema": src.get("schema"),
                "alias": src.get("identifier") or src.get("name"),
            }
        )
        if not fqn:
            continue
        src_meta = src.get("meta", {}) or {}
        partition_col = src_meta.get("partition_column")
        cluster_cols = src_meta.get("cluster_columns") or []
        size_gb = float(src_meta.get("size_gb", 0.0) or 0.0)
        if partition_col or cluster_cols or size_gb > 0:
            enrichment = MetadataCatalog()
            enrichment.add(
                TableMetadata(
                    name=fqn,
                    size_gb=size_gb,
                    partition_column=str(partition_col) if partition_col else None,
                    cluster_columns=[str(c) for c in cluster_cols],
                    require_partition_filter=bool(src_meta.get("require_partition_filter", False)),
                )
            )
            metadata_catalog.merge(enrichment)

    # 3. Extract compiled SQL targets for models & enrich model partition/cluster metadata
    targets: list[QueryTarget] = []
    manifest_nodes: dict[str, Any] = manifest.get("nodes", {})
    project_root = target_dir.parent if target_dir.name == "target" else target_dir

    for _uid, node in manifest_nodes.items():
        if node.get("resource_type") != "model":
            continue

        model_name = str(node.get("name", ""))
        config = node.get("config", {}) or {}
        fqn = _fqn_from_node(node)
        partition_col, partition_type = _extract_partition_column(config)
        cluster_cols = _extract_cluster_columns(config)
        require_pf = bool(config.get("require_partition_filter", False))

        if fqn and (partition_col or cluster_cols or require_pf):
            enrichment = MetadataCatalog()
            enrichment.add(
                TableMetadata(
                    name=fqn,
                    partition_column=partition_col,
                    partition_type=partition_type,
                    cluster_columns=cluster_cols,
                    require_partition_filter=require_pf,
                )
            )
            metadata_catalog.merge(enrichment)

        if models_filter and model_name not in models_filter:
            continue

        compiled_sql = node.get("compiled_code") or node.get("compiled_sql")
        if not compiled_sql:
            compiled_path = node.get("compiled_path")
            if compiled_path:
                candidate = project_root / compiled_path
                if not candidate.exists():
                    candidate = target_dir / compiled_path
                if candidate.exists():
                    compiled_sql = candidate.read_text(encoding="utf-8")

        if not compiled_sql or not str(compiled_sql).strip():
            continue

        original_path = str(
            node.get("original_file_path") or node.get("compiled_path") or f"{model_name}.sql"
        ).replace("\\", "/")

        materialized = config.get("materialized")
        raw_code = node.get("raw_code") or node.get("raw_sql")

        targets.append(
            QueryTarget(
                source_path=original_path,
                sql=str(compiled_sql).strip(),
                model_name=model_name,
                source_type="dbt",
                dbt_materialized=str(materialized).lower() if materialized else None,
                raw_code=str(raw_code) if raw_code else None,
            )
        )

    targets.sort(key=lambda t: t.source_path)
    return targets, metadata_catalog
