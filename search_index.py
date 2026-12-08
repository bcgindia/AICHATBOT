# SQLite-backed catalog and semantic search layer that indexes source programs and dictionary metadata.
import json
import logging
import math
import re
import sqlite3
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Iterator

from api.core.filesystem_safety import protect_paths, validate_write_destination
from unibasic.dependencies import (
    _normalize as _normalize_dependency_name,
    analyze_source,
    build_dependency_graph,
)

logger = logging.getLogger(__name__)
_cancel_requested: set[str] = set()
_test_cancel_hook = None
DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / ".aichatbot" / "catalog.sqlite3"


# Raised when the catalog search layer cannot initialize or query its SQLite index safely.
class SearchIndexError(RuntimeError):
    pass


def _protect_inventory_roots(inventory_argument: int):
    def decorate(function):
        @wraps(function)
        def guarded(*args, **kwargs):
            inventory = kwargs.get("inventory")
            if inventory is None and len(args) > inventory_argument:
                inventory = args[inventory_argument]
            roots = inventory.get("source_roots", []) if isinstance(inventory, dict) else []
            with protect_paths(Path(root) for root in roots):
                return function(*args, **kwargs)

        return guarded

    return decorate


# Reports whether the SQLite-backed search index is available for catalog lookups.
def is_configured() -> bool:
    return True


def ensure_schema_migrations(connection: sqlite3.Connection) -> None:
    """Add only missing Phase 1 checkpoint/error columns to older catalogs."""
    error_columns = {
        row["name"]: row
        for row in connection.execute("PRAGMA table_info(index_run_errors)").fetchall()
    }
    additions = (
        ("canonical_identity", "TEXT"),
        ("severity", "TEXT NOT NULL DEFAULT 'error'"),
        ("error_category", "TEXT NOT NULL DEFAULT 'processing'"),
        ("reason", "TEXT"),
        ("processing_stage", "TEXT NOT NULL DEFAULT 'index'"),
        ("detected_at", "TEXT"),
        ("retryable", "INTEGER NOT NULL DEFAULT 1"),
        ("diagnostic_detail", "TEXT"),
    )
    for name, definition in additions:
        if name not in error_columns:
            connection.execute(
                f"ALTER TABLE index_run_errors ADD COLUMN {name} {definition}"
            )


# Check whether a catalog database already exists before creating or reusing it.
def catalog_exists(path: Path | None = None) -> bool:
    return (path or DEFAULT_CATALOG_PATH).expanduser().is_file()


def record_index_error(
    run_id: str,
    source_identity: str = "",
    source_path: str = "",
    category: str = "processing",
    reason: str = "",
    stage: str = "index",
    retryable: bool = True,
    diagnostic_detail: str = "",
    severity: str = "error",
    path: Path | None = None,
) -> None:
    try:
        with _database(path) as connection:
            _schema(connection)
            ensure_schema_migrations(connection)
            connection.execute(
                """
                INSERT INTO index_run_errors(
                    run_id, canonical_identity, source_path, severity,
                    error_category, reason, processing_stage, detected_at,
                    retryable, diagnostic_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, canonical_identity, error_category, processing_stage)
                DO UPDATE SET
                    source_path=excluded.source_path,
                    severity=excluded.severity,
                    reason=excluded.reason,
                    detected_at=excluded.detected_at,
                    retryable=excluded.retryable,
                    diagnostic_detail=excluded.diagnostic_detail
                """,
                (
                    run_id,
                    source_identity,
                    source_path,
                    severity,
                    category,
                    reason[:2000],
                    stage,
                    datetime.now(timezone.utc).isoformat(),
                    1 if retryable else 0,
                    diagnostic_detail[:4000],
                ),
            )
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to record index file error.") from exc


def get_dependency_analysis_status(
    path: Path | None = None,
    configured_roots: list[Path] | None = None,
) -> dict[str, Any]:
    try:
        with _database(path) as connection:
            _schema(connection)
            row = connection.execute(
                "SELECT * FROM dependency_analysis_state WHERE id=1"
            ).fetchone()
            if not row:
                return {
                    "status": "not_available",
                    "run_id": None,
                    "program_count": 0,
                    "edge_count": 0,
                    "programs": [],
                }
            root_status = json.loads(row["root_status_json"])
            scope_roots = [Path(root).resolve() for root in root_status]
            scope_mismatch = _root_scope_mismatch(connection, configured_roots)
            programs = []
            for record in connection.execute(
                """
                SELECT a.canonical_identity, a.source_path, a.content_hash,
                       a.parse_status, a.analysis_json, s.canonical_path
                FROM dependency_program_analysis AS a
                JOIN source_files AS s
                    ON s.canonical_identity = a.canonical_identity
                WHERE s.discovery_status != 'deleted'
                ORDER BY a.source_path
                """
            ).fetchall():
                if scope_roots:
                    try:
                        canonical_path = Path(record["canonical_path"]).resolve()
                    except (OSError, RuntimeError) as exc:
                        raise SearchIndexError(
                            "Unable to resolve a catalog source identity for dependency status."
                        ) from exc
                    if not any(
                        canonical_path == root or canonical_path.is_relative_to(root)
                        for root in scope_roots
                    ):
                        continue
                analysis = json.loads(record["analysis_json"])
                programs.append({
                    "canonical_identity": record["canonical_identity"],
                    "source_path": record["source_path"],
                    "content_hash": record["content_hash"],
                    "parse_status": record["parse_status"],
                    "program_name": analysis.get("program_name"),
                    "diagnostics": analysis.get("diagnostics", []),
                })
            return {
                "status": scope_mismatch["status"] if scope_mismatch else row["status"],
                "run_id": row["run_id"],
                "updated_at": row["updated_at"],
                "root_status": root_status,
                "program_count": row["program_count"],
                "edge_count": row["edge_count"],
                "programs": programs,
                "scope_status": (
                    "configuration_mismatch" if scope_mismatch
                    else "current"
                ),
                "scope_mismatch": scope_mismatch,
            }
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to read dependency analysis status.") from exc


def _dependency_snapshot(connection: sqlite3.Connection):
    nodes = {
        str(row["node_id"]): {
            "node_id": str(row["node_id"]),
            "node_type": str(row["node_type"]),
            "name": str(row["name"]),
            "metadata": json.loads(row["metadata_json"]),
        }
        for row in connection.execute(
            "SELECT node_id, node_type, name, metadata_json FROM dependency_analysis_nodes"
        ).fetchall()
    }
    edges = [
        {
            "edge_id": str(row["edge_id"]),
            "from_node": str(row["from_node"]),
            "to_node": str(row["to_node"]),
            "relationship": str(row["relationship"]),
            "source_identity": str(row["source_identity"]),
            "source_path": str(row["source_path"]),
            "source_hash": str(row["source_hash"]),
            "evidence": str(row["evidence"]),
            "location": json.loads(row["location_json"]),
            "confidence": str(row["confidence"]),
            "resolution_status": str(row["resolution_status"]),
            "details": json.loads(row["details_json"]),
        }
        for row in connection.execute(
            """
            SELECT edge_id, from_node, to_node, relationship, source_identity,
                   source_path, source_hash, evidence, location_json, confidence,
                   resolution_status, details_json
            FROM dependency_analysis_edges
            """
        ).fetchall()
    ]
    return nodes, edges


def _root_scope_mismatch(
    connection: sqlite3.Connection,
    configured_roots: list[Path] | None,
) -> dict[str, Any] | None:
    if configured_roots is None:
        return None
    row = connection.execute(
        "SELECT root_status_json FROM dependency_analysis_state WHERE id=1"
    ).fetchone()
    if not row:
        return {
            "status": "configuration_mismatch",
            "configured_roots": [str(root.resolve()) for root in configured_roots],
            "graph_roots": [],
            "mismatched": True,
        }
    try:
        recorded = json.loads(row["root_status_json"])
    except (TypeError, json.JSONDecodeError):
        recorded = {}
    recorded_roots = {str(Path(root).resolve()) for root in recorded}
    configured = {str(root.resolve()) for root in configured_roots}
    if recorded_roots != configured:
        return {
            "status": "configuration_mismatch",
            "configured_roots": sorted(configured),
            "graph_roots": sorted(recorded_roots),
            "mismatched": True,
        }
    return None


def _find_program_nodes(nodes: dict[str, dict[str, Any]], name: str) -> list[str]:
    requested = _normalize_dependency_name(name)
    if not requested:
        return []
    matches = []
    for node_id, node in nodes.items():
        if node["node_type"] != "program":
            continue
        metadata = node["metadata"]
        aliases = {
            _normalize_dependency_name(node["name"]),
            _normalize_dependency_name(metadata.get("inventory_name")),
            _normalize_dependency_name(metadata.get("source_path")),
        }
        if requested in aliases:
            matches.append(node_id)
    return sorted(matches)


def get_program_dependency_graph(
    program: str,
    direction: str = "dependencies",
    depth: int = 1,
    limit: int = 250,
    path: Path | None = None,
    configured_roots: list[Path] | None = None,
) -> dict[str, Any]:
    if direction not in {"dependencies", "dependents"}:
        raise ValueError("Direction must be 'dependencies' or 'dependents'.")
    if depth < 1 or depth > 10 or limit < 1 or limit > 1000:
        raise ValueError("Dependency depth must be 1-10 and limit must be 1-1000.")
    try:
        with _database(path) as connection:
            _schema(connection)
            scope_mismatch = _root_scope_mismatch(connection, configured_roots)
            if scope_mismatch:
                return {
                    "status": "configuration_mismatch",
                    "scope_mismatch": scope_mismatch,
                    "program": None,
                    "direction": direction,
                    "depth": depth,
                    "truncated": False,
                    "nodes": [],
                    "edges": [],
                }
            nodes, edges = _dependency_snapshot(connection)
            matches = _find_program_nodes(nodes, program)
            if not matches:
                raise KeyError(program)
            if len(matches) > 1:
                raise ValueError(
                    "Program name is ambiguous; use a unique source-path or program alias."
                )
            start = matches[0]
            adjacency: dict[str, list[dict[str, Any]]] = {}
            for edge in edges:
                origin = (
                    edge["from_node"]
                    if direction == "dependencies"
                    else edge["to_node"]
                )
                adjacency.setdefault(origin, []).append(edge)
            queue = deque([(start, 0)])
            visited = {start}
            selected_edges: dict[str, dict[str, Any]] = {}
            selected_nodes = {start}
            truncated = False
            while queue:
                current, current_depth = queue.popleft()
                if current_depth >= depth:
                    continue
                for edge in adjacency.get(current, []):
                    if len(selected_edges) >= limit:
                        truncated = True
                        break
                    selected_edges[edge["edge_id"]] = edge
                    other = (
                        edge["to_node"]
                        if direction == "dependencies"
                        else edge["from_node"]
                    )
                    selected_nodes.add(other)
                    if (
                        nodes.get(other, {}).get("node_type") == "program"
                        and other not in visited
                    ):
                        visited.add(other)
                        queue.append((other, current_depth + 1))
                if truncated:
                    break
            return {
                "status": (
                    connection.execute(
                        "SELECT status FROM dependency_analysis_state WHERE id=1"
                    ).fetchone() or {"status": "not_available"}
                )["status"],
                "program": nodes[start],
                "direction": direction,
                "depth": depth,
                "truncated": truncated,
                "nodes": [nodes[node_id] for node_id in sorted(selected_nodes) if node_id in nodes],
                "edges": list(selected_edges.values()),
            }
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to query dependency relationships.") from exc


def trace_dependency_workflow(
    source: str,
    target: str,
    max_depth: int = 10,
    limit: int = 50,
    path: Path | None = None,
    configured_roots: list[Path] | None = None,
) -> dict[str, Any]:
    if max_depth < 1 or max_depth > 20 or limit < 1 or limit > 100:
        raise ValueError("Trace depth must be 1-20 and limit must be 1-100.")
    try:
        with _database(path) as connection:
            _schema(connection)
            scope_mismatch = _root_scope_mismatch(connection, configured_roots)
            if scope_mismatch:
                return {
                    "status": "configuration_mismatch",
                    "scope_mismatch": scope_mismatch,
                    "source": None,
                    "target": None,
                    "max_depth": max_depth,
                    "truncated": False,
                    "paths": [],
                }
            nodes, edges = _dependency_snapshot(connection)
            sources = _find_program_nodes(nodes, source)
            targets = _find_program_nodes(nodes, target)
            if not sources or not targets:
                raise KeyError(source if not sources else target)
            if len(sources) != 1 or len(targets) != 1:
                raise ValueError("Source and target names must resolve to one program each.")
            start, end = sources[0], targets[0]
            adjacency: dict[str, list[dict[str, Any]]] = {}
            for edge in edges:
                if (
                    edge["relationship"] == "calls"
                    and edge["resolution_status"] in {"resolved", "inferred"}
                    and nodes.get(edge["from_node"], {}).get("node_type") == "program"
                    and nodes.get(edge["to_node"], {}).get("node_type") == "program"
                ):
                    adjacency.setdefault(edge["from_node"], []).append(edge)
            queue = deque([(start, [], {start})])
            paths = []
            explored_paths = 0
            search_limit = max(1000, limit * 100)
            while queue and len(paths) < limit and explored_paths < search_limit:
                current, path_edges, visited = queue.popleft()
                explored_paths += 1
                if current == end:
                    paths.append({
                        "programs": [start] + [edge["to_node"] for edge in path_edges],
                        "edges": path_edges,
                    })
                    continue
                if len(path_edges) >= max_depth:
                    continue
                for edge in adjacency.get(current, []):
                    next_node = edge["to_node"]
                    if next_node in visited:
                        continue
                    queue.append((
                        next_node,
                        [*path_edges, edge],
                        {*visited, next_node},
                    ))
            state = connection.execute(
                "SELECT status FROM dependency_analysis_state WHERE id=1"
            ).fetchone()
            return {
                "status": state["status"] if state else "not_available",
                "source": nodes[start],
                "target": nodes[end],
                "max_depth": max_depth,
                "truncated": bool(queue) and (
                    len(paths) == limit or explored_paths >= search_limit
                ),
                "paths": [
                    {
                        "programs": [nodes[node_id] for node_id in item["programs"]],
                        "edges": item["edges"],
                    }
                    for item in paths
                ],
            }
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to trace dependency workflow.") from exc


def get_dependency_cycles(
    limit: int = 100,
    path: Path | None = None,
    configured_roots: list[Path] | None = None,
) -> dict[str, Any]:
    if limit < 1 or limit > 500:
        raise ValueError("Cycle result limit must be 1-500.")
    try:
        with _database(path) as connection:
            _schema(connection)
            scope_mismatch = _root_scope_mismatch(connection, configured_roots)
            if scope_mismatch:
                return {
                    "status": "configuration_mismatch",
                    "scope_mismatch": scope_mismatch,
                    "cycles": [],
                    "count": 0,
                    "truncated": False,
                }
            nodes, edges = _dependency_snapshot(connection)
            programs = {
                node_id for node_id, node in nodes.items()
                if node["node_type"] == "program"
            }
            adjacency: dict[str, list[str]] = {node_id: [] for node_id in programs}
            for edge in edges:
                if (
                    edge["relationship"] == "calls"
                    and edge["resolution_status"] in {"resolved", "inferred"}
                    and edge["from_node"] in programs
                    and edge["to_node"] in programs
                ):
                    adjacency[edge["from_node"]].append(edge["to_node"])

            reverse_adjacency: dict[str, list[str]] = {
                node_id: [] for node_id in programs
            }
            for source_id, targets in adjacency.items():
                for target_id in targets:
                    reverse_adjacency[target_id].append(source_id)

            visited: set[str] = set()
            finish_order: list[str] = []
            for root in programs:
                if root in visited:
                    continue
                stack = [(root, False)]
                while stack:
                    node_id, expanded = stack.pop()
                    if expanded:
                        finish_order.append(node_id)
                        continue
                    if node_id in visited:
                        continue
                    visited.add(node_id)
                    stack.append((node_id, True))
                    stack.extend(
                        (target_id, False)
                        for target_id in adjacency[node_id]
                        if target_id not in visited
                    )

            visited.clear()
            components: list[list[str]] = []
            for root in reversed(finish_order):
                if root in visited:
                    continue
                component = []
                stack = [root]
                visited.add(root)
                while stack:
                    node_id = stack.pop()
                    component.append(node_id)
                    for target_id in reverse_adjacency[node_id]:
                        if target_id not in visited:
                            visited.add(target_id)
                            stack.append(target_id)
                if len(component) > 1 or root in adjacency[root]:
                    components.append(component)
            components.sort(key=lambda group: min(group))
            limited = components[:limit]
            state = connection.execute(
                "SELECT status FROM dependency_analysis_state WHERE id=1"
            ).fetchone()
            return {
                "status": state["status"] if state else "not_available",
                "cycles": [
                    {
                        "programs": [nodes[node_id] for node_id in sorted(component)],
                        "edges": [
                            edge for edge in edges
                            if edge["relationship"] == "calls"
                            and edge["from_node"] in component
                            and edge["to_node"] in component
                        ],
                    }
                    for component in limited
                ],
                "count": len(components),
                "truncated": len(components) > limit,
            }
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to find dependency cycles.") from exc


def get_index_status(path: Path | None = None) -> dict[str, Any]:
    try:
        with _database(path) as connection:
            _schema(connection)
            ensure_schema_migrations(connection)
            row = connection.execute(
                "SELECT * FROM index_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            if not row:
                return {"status": "never_run", "run": None}
            run = dict(row)
            checkpoint = connection.execute(
                "SELECT * FROM index_run_checkpoints WHERE run_id=?",
                (run["run_id"],),
            ).fetchone()
            error_summary = [
                dict(error)
                for error in connection.execute(
                    """
                    SELECT error_category, severity, COUNT(*) AS count
                    FROM index_run_errors
                    WHERE run_id=?
                    GROUP BY error_category, severity
                    ORDER BY error_category
                    """,
                    (run["run_id"],),
                ).fetchall()
            ]
            return {
                "status": str(row["status"]),
                "run": run,
                "checkpoint": dict(checkpoint) if checkpoint else None,
                "error_summary": error_summary,
            }
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to read index status.") from exc


def get_index_run(run_id: str, path: Path | None = None) -> dict[str, Any]:
    try:
        with _database(path) as connection:
            _schema(connection)
            ensure_schema_migrations(connection)
            row = connection.execute(
                "SELECT * FROM index_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if not row:
                raise KeyError(run_id)
            errors = [
                dict(error)
                for error in connection.execute(
                    """
                    SELECT canonical_identity, source_path, severity, error_category,
                           reason, processing_stage, detected_at, retryable,
                           diagnostic_detail
                    FROM index_run_errors
                    WHERE run_id=?
                    ORDER BY detected_at, source_path
                    """,
                    (run_id,),
                ).fetchall()
            ]
            return {"run": dict(row), "errors": errors}
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to read index run.") from exc


def cancel_index_run(run_id: str, path: Path | None = None) -> dict[str, str]:
    _cancel_requested.add(run_id)
    try:
        with _database(path) as connection:
            _schema(connection)
            connection.execute(
                """
                UPDATE index_runs
                SET status='cancelled',
                    completed_at=?,
                    message='Cancellation requested; no completion cleanup was performed.'
                WHERE run_id=? AND status='running'
                """,
                (datetime.now(timezone.utc).isoformat(), run_id),
            )
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to persist index cancellation.") from exc
    return {"run_id": run_id, "status": "cancellation_requested"}


@_protect_inventory_roots(1)
def resume_inventory(
    run_id: str,
    inventory: dict[str, Any],
    path: Path | None = None,
    batch_size: int = 100,
) -> dict[str, int | str]:
    with _database(path) as connection:
        _schema(connection)
        ensure_schema_migrations(connection)
        row = connection.execute(
            "SELECT status FROM index_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if not row or str(row["status"]) not in {"interrupted", "failed", "cancelled"}:
            raise KeyError(run_id)
        checkpoint = connection.execute(
            "SELECT * FROM index_run_checkpoints WHERE run_id=?",
            (run_id,),
        ).fetchone()
        connection.execute(
            "UPDATE index_runs SET status='running', completed_at=NULL, batch_size=?, message='Resuming from persisted checkpoint.' WHERE run_id=?",
            (batch_size, run_id),
        )
    try:
        return ingest_inventory(
            inventory,
            path,
            incremental=True,
            batch_size=batch_size,
            run_id=run_id,
            resume_run_id=run_id,
        )
    except Exception:
        with _database(path) as connection:
            connection.execute(
                """
                UPDATE index_runs
                SET status='failed',
                    completed_at=?,
                    message='Resume failed; prior completed source records remain preserved.'
                WHERE run_id=?
                """,
                (datetime.now(timezone.utc).isoformat(), run_id),
            )
        raise


# Open a SQLite connection to the project catalog and ensure parent folders exist.
def _connect(path: Path | None = None) -> sqlite3.Connection:
    catalog_path = validate_write_destination(path or DEFAULT_CATALOG_PATH)
    parent = validate_write_destination(
        catalog_path.parent,
        allow_protected_descendants=True,
    )
    for suffix in ("-wal", "-shm", "-journal"):
        validate_write_destination(Path(str(catalog_path) + suffix))
    parent.mkdir(parents=True, exist_ok=True)
    catalog_path = validate_write_destination(catalog_path)
    validate_write_destination(
        catalog_path.parent,
        allow_protected_descendants=True,
    )
    for suffix in ("-wal", "-shm", "-journal"):
        validate_write_destination(Path(str(catalog_path) + suffix))
    connection = sqlite3.connect(catalog_path, timeout=30)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA temp_store = MEMORY")
        for suffix in ("-wal", "-shm", "-journal"):
            validate_write_destination(Path(str(catalog_path) + suffix))
        connection.execute("PRAGMA journal_mode = WAL")
        return connection
    except Exception:
        connection.close()
        raise


# Remove endpoint paths from SQLite catalogs created by earlier application versions.
def _remove_legacy_endpoint_catalog(connection: sqlite3.Connection) -> None:
    legacy_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'service_catalog'"
    ).fetchone()
    if not legacy_table:
        return

    tables = {
        row["name"]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if "code_programs" in tables:
        rows = connection.execute(
            "SELECT id, metadata, search_document FROM code_programs"
        ).fetchall()
        documents_changed = False
        for row in rows:
            metadata = json.loads(row["metadata"])
            service = metadata.get("mvis_service")
            if isinstance(service, dict):
                service.pop("endpoint", None)
                service.pop("endpoint_status", None)
            document = "\n".join(
                line for line in row["search_document"].splitlines()
                if not line.startswith("Endpoint: ")
            )
            if document != row["search_document"]:
                documents_changed = True
            connection.execute(
                "UPDATE code_programs SET metadata = ?, search_document = ? WHERE id = ?",
                (_json(metadata), document, row["id"]),
            )

        if "program_fts" in tables:
            connection.execute("DELETE FROM program_fts")
            connection.execute(
                """
                INSERT INTO program_fts(rowid, name, source_path, purpose, search_document)
                SELECT id, name, source_path, purpose, search_document FROM code_programs
                """
            )
        if documents_changed and "program_vector_terms" in tables:
            _rebuild_program_vector_terms(connection)

    if "dependency_graph_nodes" in tables:
        endpoint_ids = [
            row["node_id"]
            for row in connection.execute(
                "SELECT node_id FROM dependency_graph_nodes WHERE node_type = 'endpoint'"
            )
        ]
        if endpoint_ids:
            placeholders = ",".join("?" for _ in endpoint_ids)
            connection.execute(
                f"DELETE FROM dependency_graph_edges WHERE from_node IN ({placeholders}) OR to_node IN ({placeholders})",
                (*endpoint_ids, *endpoint_ids),
            )
            connection.execute(
                f"DELETE FROM dependency_graph_nodes WHERE node_id IN ({placeholders})",
                endpoint_ids,
            )
        connection.execute(
            "DELETE FROM dependency_graph_edges WHERE relationship = 'exposes'"
        )

    connection.execute("DROP TABLE service_catalog")


def _rebuild_program_vector_terms(connection: sqlite3.Connection) -> None:
    documents = connection.execute(
        "SELECT id, search_document FROM code_programs"
    ).fetchall()
    document_terms = [
        (int(row["id"]), Counter(_vector_tokens(row["search_document"])))
        for row in documents
    ]
    document_frequencies: Counter[str] = Counter()
    for _, terms in document_terms:
        document_frequencies.update(terms.keys())
    document_count = len(document_terms)
    connection.execute("DELETE FROM program_vector_terms")
    for program_id, terms in document_terms:
        term_weights = {
            term: (1 + math.log(frequency))
            * (math.log((document_count + 1) / (document_frequencies[term] + 1)) + 1)
            for term, frequency in terms.items()
        }
        norm = math.sqrt(sum(weight * weight for weight in term_weights.values()))
        connection.executemany(
            """
            INSERT INTO program_vector_terms(program_id, term, weight, norm)
            VALUES (?, ?, ?, ?)
            """,
            [
                (program_id, term, weight, norm)
                for term, weight in term_weights.items()
            ],
        )


@contextmanager
# Ensure each catalog transaction is committed or rolled back by the context manager.
def _database(
    path: Path | None = None,
    *,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    connection = _connect(path)
    try:
        if immediate:
            connection.execute("BEGIN IMMEDIATE")
        _remove_legacy_endpoint_catalog(connection)
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# Create the tables and virtual indexes that power exact, field, and semantic program search.
def _schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS code_programs (
            id INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            program_type TEXT NOT NULL,
            purpose TEXT NOT NULL,
            source_text TEXT NOT NULL,
            metadata TEXT NOT NULL,
            search_document TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS universe_files (
            name TEXT PRIMARY KEY COLLATE NOCASE,
            metadata TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dictionary_fields (
            file_name TEXT NOT NULL REFERENCES universe_files(name) ON DELETE CASCADE,
            field_name TEXT NOT NULL,
            attribute INTEGER,
            field_type TEXT,
            description TEXT NOT NULL DEFAULT '',
            metadata TEXT NOT NULL,
            PRIMARY KEY (file_name, field_name)
        );
        CREATE TABLE IF NOT EXISTS program_dependencies (
            source_path TEXT NOT NULL REFERENCES code_programs(source_path) ON DELETE CASCADE,
            target_type TEXT NOT NULL,
            target_name TEXT NOT NULL,
            relationship TEXT NOT NULL,
            PRIMARY KEY (source_path, target_type, target_name, relationship)
        );
        CREATE TABLE IF NOT EXISTS dependency_graph_nodes (
            node_id TEXT PRIMARY KEY,
            node_type TEXT NOT NULL,
            metadata TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dependency_graph_edges (
            from_node TEXT NOT NULL REFERENCES dependency_graph_nodes(node_id) ON DELETE CASCADE,
            to_node TEXT NOT NULL REFERENCES dependency_graph_nodes(node_id) ON DELETE CASCADE,
            relationship TEXT NOT NULL,
            PRIMARY KEY (from_node, to_node, relationship)
        );
        CREATE TABLE IF NOT EXISTS dependency_program_analysis (
            canonical_identity TEXT PRIMARY KEY,
            source_path TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            parse_status TEXT NOT NULL,
            analysis_json TEXT NOT NULL,
            analyzed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dependency_analysis_nodes (
            node_id TEXT PRIMARY KEY,
            node_type TEXT NOT NULL,
            name TEXT NOT NULL,
            metadata_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dependency_analysis_edges (
            edge_id TEXT PRIMARY KEY,
            from_node TEXT NOT NULL REFERENCES dependency_analysis_nodes(node_id) ON DELETE CASCADE,
            to_node TEXT NOT NULL REFERENCES dependency_analysis_nodes(node_id) ON DELETE CASCADE,
            relationship TEXT NOT NULL,
            source_identity TEXT NOT NULL,
            source_path TEXT NOT NULL,
            source_hash TEXT NOT NULL,
            evidence TEXT NOT NULL,
            location_json TEXT NOT NULL,
            confidence TEXT NOT NULL,
            resolution_status TEXT NOT NULL,
            details_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dependency_analysis_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            status TEXT NOT NULL,
            run_id TEXT,
            updated_at TEXT NOT NULL,
            root_status_json TEXT NOT NULL,
            program_count INTEGER NOT NULL DEFAULT 0,
            edge_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS source_lines (
            id INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL REFERENCES code_programs(source_path) ON DELETE CASCADE,
            line_number INTEGER NOT NULL,
            line_text TEXT NOT NULL,
            UNIQUE (source_path, line_number)
        );
        CREATE TABLE IF NOT EXISTS program_vector_terms (
            program_id INTEGER NOT NULL REFERENCES code_programs(id) ON DELETE CASCADE,
            term TEXT NOT NULL,
            weight REAL NOT NULL,
            norm REAL NOT NULL,
            PRIMARY KEY (program_id, term)
        );
        CREATE INDEX IF NOT EXISTS program_dependencies_target_idx
            ON program_dependencies(target_name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS dictionary_fields_name_idx
            ON dictionary_fields(field_name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS program_vector_terms_term_idx
            ON program_vector_terms(term);
        CREATE VIRTUAL TABLE IF NOT EXISTS program_fts USING fts5(
            name, source_path, purpose, search_document,
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS source_line_fts USING fts5(
            line_text, source_path UNINDEXED, line_number UNINDEXED,
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TABLE IF NOT EXISTS phase4_generation_audit (
            request_id TEXT PRIMARY KEY,
            workflow TEXT NOT NULL,
            status TEXT NOT NULL,
            questionnaire_json TEXT NOT NULL,
            candidate_list_json TEXT NOT NULL,
            rejected_candidates_json TEXT NOT NULL,
            generation_specification_json TEXT NOT NULL,
            openai_status TEXT NOT NULL,
            reuse_check_json TEXT NOT NULL,
            preview_artifact_id TEXT,
            generated_source_hash TEXT,
            parser_status TEXT,
            error_detail TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_files (
            canonical_identity TEXT PRIMARY KEY,
            canonical_path TEXT NOT NULL,
            original_source_path TEXT NOT NULL,
            relative_source_path TEXT NOT NULL,
            account_context TEXT NOT NULL DEFAULT '',
            library_path TEXT NOT NULL DEFAULT '',
            file_type TEXT NOT NULL,
            classification TEXT NOT NULL DEFAULT '',
            file_size INTEGER NOT NULL DEFAULT 0,
            last_modified TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            discovery_status TEXT NOT NULL DEFAULT 'discovered',
            indexing_status TEXT NOT NULL DEFAULT 'pending',
            skip_reason TEXT,
            error TEXT,
            UNIQUE(relative_source_path)
        );
        CREATE TABLE IF NOT EXISTS index_runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            total_discovered INTEGER NOT NULL DEFAULT 0,
            total_programs INTEGER NOT NULL DEFAULT 0,
            new_files INTEGER NOT NULL DEFAULT 0,
            changed_files INTEGER NOT NULL DEFAULT 0,
            unchanged_files INTEGER NOT NULL DEFAULT 0,
            deleted_files INTEGER NOT NULL DEFAULT 0,
            skipped_files INTEGER NOT NULL DEFAULT 0,
            error_files INTEGER NOT NULL DEFAULT 0,
            batch_size INTEGER NOT NULL DEFAULT 100,
            message TEXT
        );
        CREATE TABLE IF NOT EXISTS index_run_errors (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES index_runs(run_id) ON DELETE CASCADE,
            canonical_identity TEXT,
            source_path TEXT,
            severity TEXT NOT NULL DEFAULT 'error',
            error_category TEXT NOT NULL DEFAULT 'processing',
            reason TEXT NOT NULL,
            processing_stage TEXT NOT NULL DEFAULT 'index',
            detected_at TEXT NOT NULL,
            retryable INTEGER NOT NULL DEFAULT 1,
            diagnostic_detail TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS index_run_errors_unique_idx
            ON index_run_errors(run_id, canonical_identity, error_category, processing_stage);
        CREATE TABLE IF NOT EXISTS index_run_checkpoints (
            run_id TEXT PRIMARY KEY REFERENCES index_runs(run_id) ON DELETE CASCADE,
            last_canonical_identity TEXT,
            last_source_path TEXT,
            processed_files INTEGER NOT NULL DEFAULT 0,
            pending_files INTEGER NOT NULL DEFAULT 0,
            scan_roots_json TEXT NOT NULL DEFAULT '[]',
            discovered_ids_json TEXT NOT NULL DEFAULT '[]',
            root_status_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS index_run_files (
            run_id TEXT NOT NULL REFERENCES index_runs(run_id) ON DELETE CASCADE,
            canonical_identity TEXT NOT NULL,
            source_path TEXT NOT NULL,
            status TEXT NOT NULL,
            content_hash TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            processed_at TEXT,
            PRIMARY KEY(run_id, canonical_identity)
        );
        CREATE INDEX IF NOT EXISTS index_run_files_pending_idx
            ON index_run_files(run_id, status);
        CREATE INDEX IF NOT EXISTS source_files_hash_idx ON source_files(content_hash);
        CREATE INDEX IF NOT EXISTS source_files_status_idx ON source_files(indexing_status);
        CREATE INDEX IF NOT EXISTS dependency_analysis_edges_from_idx
            ON dependency_analysis_edges(from_node, relationship);
        CREATE INDEX IF NOT EXISTS dependency_analysis_edges_to_idx
            ON dependency_analysis_edges(to_node, relationship);
        CREATE INDEX IF NOT EXISTS dependency_analysis_edges_source_idx
            ON dependency_analysis_edges(source_identity);
        CREATE INDEX IF NOT EXISTS dependency_program_analysis_hash_idx
            ON dependency_program_analysis(content_hash);
        """
    )


# Serialize metadata into compact JSON so it can be stored in SQLite rows.
def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def record_phase4_generation_audit(
    request_id: str,
    *,
    workflow: str,
    status: str,
    questionnaire: dict[str, Any],
    candidate_list: list[dict[str, Any]],
    rejected_candidates: list[dict[str, Any]],
    generation_specification: dict[str, Any],
    openai_status: str,
    reuse_check: dict[str, Any] | None = None,
    preview_artifact_id: str | None = None,
    generated_source_hash: str | None = None,
    parser_status: str | None = None,
    error_detail: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _database(path) as connection:
            _schema(connection)
            connection.execute(
                """
                INSERT INTO phase4_generation_audit(
                    request_id, workflow, status, questionnaire_json,
                    candidate_list_json, rejected_candidates_json,
                    generation_specification_json, openai_status,
                    reuse_check_json, preview_artifact_id,
                    generated_source_hash, parser_status, error_detail,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO UPDATE SET
                    workflow=excluded.workflow,
                    status=excluded.status,
                    questionnaire_json=excluded.questionnaire_json,
                    candidate_list_json=excluded.candidate_list_json,
                    rejected_candidates_json=excluded.rejected_candidates_json,
                    generation_specification_json=excluded.generation_specification_json,
                    openai_status=excluded.openai_status,
                    reuse_check_json=excluded.reuse_check_json,
                    preview_artifact_id=excluded.preview_artifact_id,
                    generated_source_hash=excluded.generated_source_hash,
                    parser_status=excluded.parser_status,
                    error_detail=excluded.error_detail,
                    updated_at=excluded.updated_at
                """,
                (
                    request_id,
                    workflow,
                    status,
                    _json(questionnaire),
                    _json(candidate_list),
                    _json(rejected_candidates),
                    _json(generation_specification),
                    openai_status,
                    _json(reuse_check or {}),
                    preview_artifact_id,
                    generated_source_hash,
                    parser_status,
                    error_detail[:4000],
                    now,
                    now,
                ),
            )
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to persist Phase 4 generation audit.") from exc
    return get_phase4_generation_audit(request_id, path)


def get_phase4_generation_audit(
    request_id: str,
    path: Path | None = None,
) -> dict[str, Any]:
    try:
        with _database(path) as connection:
            _schema(connection)
            row = connection.execute(
                "SELECT * FROM phase4_generation_audit WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if not row:
                raise KeyError(request_id)
            audit = dict(row)
            for field in (
                "questionnaire_json",
                "candidate_list_json",
                "rejected_candidates_json",
                "generation_specification_json",
                "reuse_check_json",
            ):
                audit[field] = json.loads(audit[field])
            audit["questionnaire"] = audit.pop("questionnaire_json")
            audit["candidate_list"] = audit.pop("candidate_list_json")
            audit["rejected_candidates"] = audit.pop("rejected_candidates_json")
            audit["generation_specification"] = audit.pop("generation_specification_json")
            audit["reuse_check"] = audit.pop("reuse_check_json")
            return audit
    except sqlite3.Error as exc:
        raise SearchIndexError("Unable to read Phase 4 generation audit.") from exc


# Build the searchable text blob used for FTS and exact matching across program metadata.
def _update_dependency_analysis(
    connection: sqlite3.Connection,
    inventory: dict[str, Any],
    deleted_ids: set[str],
    cancelled: bool,
    run_id: str,
) -> None:
    root_status = inventory.get("root_status", {})
    now = datetime.now(timezone.utc).isoformat()
    if cancelled:
        connection.execute(
            """
            INSERT INTO dependency_analysis_state(
                id, status, run_id, updated_at, root_status_json
            ) VALUES (1, 'stale', ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status='stale',
                run_id=excluded.run_id,
                updated_at=excluded.updated_at,
                root_status_json=excluded.root_status_json
            """,
            (run_id, now, _json(root_status)),
        )
        return

    unavailable_ids = {
        str(item["canonical_identity"])
        for item in inventory.get("source_files", [])
        if isinstance(item, dict)
        and item.get("canonical_identity")
        and str(item.get("indexing_status", "")).casefold() in {"skipped", "error", "deleted"}
    }
    stale_ids = set(deleted_ids) | unavailable_ids
    if stale_ids:
        placeholders = ",".join("?" for _ in stale_ids)
        connection.execute(
            f"DELETE FROM dependency_program_analysis WHERE canonical_identity IN ({placeholders})",
            tuple(stale_ids),
        )

    program_records = [
        item for item in inventory.get("programs", [])
        if isinstance(item, dict) and item.get("canonical_identity")
    ]
    if not program_records and not connection.execute(
        "SELECT 1 FROM dependency_program_analysis LIMIT 1"
    ).fetchone():
        return

    if deleted_ids:
        placeholders = ",".join("?" for _ in deleted_ids)
        connection.execute(
            f"DELETE FROM dependency_program_analysis WHERE canonical_identity IN ({placeholders})",
            tuple(deleted_ids),
        )

    cached = {
        str(row["canonical_identity"]): dict(row)
        for row in connection.execute(
            "SELECT canonical_identity, content_hash FROM dependency_program_analysis"
        ).fetchall()
    }
    for program in program_records:
        identity = str(program["canonical_identity"])
        content_hash = str(program.get("content_hash", ""))
        if content_hash and cached.get(identity, {}).get("content_hash") == content_hash:
            continue
        source_text = program.get("_source_text")
        if isinstance(source_text, str):
            analysis = analyze_source(
                source_text,
                inventory_name=str(program.get("name", "")),
            )
        else:
            analysis = {
                "program_name": str(program.get("name", "")),
                "inventory_name": str(program.get("name", "")),
                "program_type": str(program.get("type", "UNKNOWN")),
                "parameters": [],
                "parse_status": "unavailable",
                "diagnostics": [{
                    "code": "SOURCE_TEXT_UNAVAILABLE",
                    "message": "Source text was not supplied for dependency analysis.",
                    "severity": "error",
                    "location": {
                        "line": 1,
                        "column": 1,
                        "end_line": 1,
                        "end_column": 1,
                    },
                }],
                "labels": [],
                "assignments": [],
                "facts": {},
            }
        connection.execute(
            """
            INSERT INTO dependency_program_analysis(
                canonical_identity, source_path, content_hash, parse_status,
                analysis_json, analyzed_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical_identity) DO UPDATE SET
                source_path=excluded.source_path,
                content_hash=excluded.content_hash,
                parse_status=excluded.parse_status,
                analysis_json=excluded.analysis_json,
                analyzed_at=excluded.analyzed_at
            """,
            (
                identity,
                str(program.get("source_path", "")),
                content_hash,
                str(analysis["parse_status"]),
                _json(analysis),
                now,
            ),
        )

    analyses = [
        {
            "canonical_identity": str(row["canonical_identity"]),
            "source_path": str(row["source_path"]),
            "content_hash": str(row["content_hash"]),
            "analysis": json.loads(row["analysis_json"]),
        }
        for row in connection.execute(
            """
            SELECT canonical_identity, source_path, content_hash, analysis_json
            FROM dependency_program_analysis
            """
        ).fetchall()
    ]
    source_files = [
        dict(row)
        for row in connection.execute(
            """
            SELECT canonical_identity, canonical_path, relative_source_path,
                   content_hash, file_type, discovery_status, indexing_status
            FROM source_files
            WHERE discovery_status != 'deleted'
            """
        ).fetchall()
    ]
    inventory_sources = {
        str(item.get("canonical_identity", "")): item
        for item in inventory.get("source_files", [])
        if isinstance(item, dict)
    }
    for source in source_files:
        inventory_source = inventory_sources.get(str(source["canonical_identity"]), {})
        for evidence_field in (
            "known_external_routines",
            "external_routines",
            "external_calls",
        ):
            if evidence_field in inventory_source:
                source[evidence_field] = inventory_source[evidence_field]
    configured_roots = [
        Path(root).resolve()
        for root in inventory.get("source_roots", [])
    ]
    if configured_roots:
        active_sources = []
        for source in source_files:
            canonical_path_value = str(source.get("canonical_path", ""))
            if not canonical_path_value:
                raise SearchIndexError(
                    "A catalog source is missing its canonical path for dependency analysis."
                )
            try:
                canonical_path = Path(canonical_path_value).resolve()
            except (OSError, RuntimeError) as exc:
                raise SearchIndexError(
                    "Unable to resolve a catalog source identity for dependency analysis."
                ) from exc
            if any(
                canonical_path == root or canonical_path.is_relative_to(root)
                for root in configured_roots
            ):
                active_sources.append(source)
        active_identities = {
            str(source["canonical_identity"])
            for source in active_sources
        }
        source_files = active_sources
        analyses = [
            item for item in analyses
            if item["canonical_identity"] in active_identities
        ]
    nodes, edges = build_dependency_graph(analyses, source_files)
    connection.execute("DELETE FROM dependency_analysis_edges")
    connection.execute("DELETE FROM dependency_analysis_nodes")
    connection.executemany(
        """
        INSERT INTO dependency_analysis_nodes(node_id, node_type, name, metadata_json)
        VALUES (?, ?, ?, ?)
        """,
        [
            (
                node["node_id"],
                node["node_type"],
                node["name"],
                _json(node["metadata"]),
            )
            for node in nodes
        ],
    )
    connection.executemany(
        """
        INSERT INTO dependency_analysis_edges(
            edge_id, from_node, to_node, relationship, source_identity,
            source_path, source_hash, evidence, location_json, confidence,
            resolution_status, details_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                edge["edge_id"],
                edge["from_node"],
                edge["to_node"],
                edge["relationship"],
                edge["source_identity"],
                edge["source_path"],
                edge["source_hash"],
                edge["evidence"],
                _json(edge["location"]),
                edge["confidence"],
                edge["resolution_status"],
                _json(edge["details"]),
            )
            for edge in edges
        ],
    )

    incomplete_roots = any(
        not isinstance(status, dict) or status.get("status") != "complete"
        for status in root_status.values()
    ) or not root_status
    has_failed_source = any(
        str(item.get("indexing_status", "")).casefold() in {"error", "skipped"}
        for item in source_files
    )
    has_partial_parse = any(
        str(item["analysis"].get("parse_status", "invalid")) != "valid"
        for item in analyses
    )
    status = (
        "partial"
        if incomplete_roots or has_failed_source or has_partial_parse
        else "complete"
    )
    connection.execute(
        """
        INSERT INTO dependency_analysis_state(
            id, status, run_id, updated_at, root_status_json,
            program_count, edge_count
        ) VALUES (1, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            status=excluded.status,
            run_id=excluded.run_id,
            updated_at=excluded.updated_at,
            root_status_json=excluded.root_status_json,
            program_count=excluded.program_count,
            edge_count=excluded.edge_count
        """,
        (status, run_id, now, _json(root_status), len(analyses), len(edges)),
    )


def _program_search_document(
    program: dict[str, Any],
    dictionary_by_file: dict[str, list[dict[str, Any]]],
) -> str:
    dependencies = program.get("dependencies") or {}
    service = program.get("mvis_service") or {}
    opened_fields = [
        f"{field.get('name', '')} {field.get('description', '')}"
        for file_name in dependencies.get("opened_files", [])
        for field in dictionary_by_file.get(str(file_name).casefold(), [])
    ]
    operations = program.get("database_operations") or {}
    business_rules = program.get("business_rule_candidates") or []
    return "\n".join(
        str(part)
        for part in (
            program.get("name", ""),
            program.get("purpose", ""),
            program.get("search_text", ""),
            "Files: " + " ".join(dependencies.get("opened_files", [])),
            "Dictionary fields: " + " ".join(opened_fields),
            "Calls: " + " ".join(dependencies.get("called_programs", [])),
            "Internal routines: " + " ".join(dependencies.get("gosub_labels", [])),
            "Service inputs: " + " ".join(service.get("inputs", [])),
            "Service outputs: " + " ".join(service.get("outputs", [])),
            "Database operations: " + " ".join(
                str(operation.get("statement", ""))
                for statements in operations.values()
                for operation in statements
            ),
            "Business rules: " + " ".join(
                str(rule.get("statement", "")) for rule in business_rules
            ),
        )
        if part
    )[:50_000]


# Load the inventory into the SQLite catalog and replace stale records before running queries.
@_protect_inventory_roots(0)
def ingest_inventory(
    inventory: dict[str, Any],
    path: Path | None = None,
    incremental: bool = False,
    batch_size: int = 100,
    run_id: str | None = None,
    resume_run_id: str | None = None,
) -> dict[str, int | str]:
    programs = inventory.get("programs", [])
    files = inventory.get("files", [])
    if not isinstance(programs, list) or not isinstance(files, list):
        raise ValueError("The source inventory has an invalid program or file catalog.")

    dictionary_by_file = {
        str(file_entry.get("name", "")).casefold(): file_entry.get("dictionary_fields", [])
        for file_entry in files
    }
    try:
        with _database(path) as connection:
            _schema(connection)
            connection.execute(
                """
                UPDATE index_runs
                SET status='interrupted',
                    completed_at=?,
                    message='Marked interrupted before a later indexing run started.'
                WHERE status='running'
                    AND (? IS NULL OR run_id != ?)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    resume_run_id,
                    resume_run_id,
                ),
            )
            run_id = run_id or uuid.uuid4().hex
            source_files = inventory.get("source_files", [])
            source_files_by_identity = {
                str(item.get("canonical_identity", "")): item
                for item in source_files if isinstance(item, dict) and item.get("canonical_identity")
            }
            root_status = inventory.get("root_status", {})
            if resume_run_id:
                connection.execute(
                    """
                    UPDATE index_runs
                    SET status='running',
                        completed_at=NULL,
                        batch_size=?,
                        message='Resuming from persisted checkpoint.'
                    WHERE run_id=?
                    """,
                    (batch_size, run_id),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO index_runs(run_id, status, started_at, batch_size, message)
                    VALUES (?, 'running', ?, ?, 'Indexing source inventory.')
                    """,
                    (run_id, datetime.now(timezone.utc).isoformat(), batch_size),
                )
            connection.execute(
                """
                INSERT INTO index_run_checkpoints(
                    run_id, processed_files, pending_files,
                    scan_roots_json, discovered_ids_json, root_status_json, updated_at
                ) VALUES (?, 0, 0, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    processed_files=0,
                    pending_files=0,
                    scan_roots_json=excluded.scan_roots_json,
                    discovered_ids_json=excluded.discovered_ids_json,
                    root_status_json=excluded.root_status_json,
                    updated_at=excluded.updated_at
                """,
                (
                    run_id,
                    _json(inventory.get("source_roots", [])),
                    _json(list(source_files_by_identity.keys())),
                    _json(root_status),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            cancelled = False
            if _test_cancel_hook is not None:
                _test_cancel_hook(run_id)
                if run_id in _cancel_requested:
                    cancelled = True
                    _cancel_requested.discard(run_id)
            complete_roots = {
                str(root).casefold()
                for root, status in root_status.items()
                if isinstance(status, dict) and status.get("status") == "complete"
            }
            existing = {
                str(row["canonical_identity"]): dict(row)
                for row in connection.execute(
                    "SELECT canonical_identity, canonical_path, relative_source_path, content_hash, indexing_status FROM source_files"
                ).fetchall()
            }
            if resume_run_id:
                checkpoint = connection.execute(
                    "SELECT * FROM index_run_checkpoints WHERE run_id=?",
                    (resume_run_id,),
                ).fetchone()
                previously_processed = {
                    str(row["canonical_identity"])
                    for row in connection.execute(
                        "SELECT canonical_identity FROM index_run_files WHERE run_id=? AND status='completed'",
                        (resume_run_id,),
                    ).fetchall()
                }
            else:
                checkpoint = None
                previously_processed = set()
                for identity, metadata in source_files_by_identity.items():
                    connection.execute(
                        """
                        INSERT INTO index_run_files(
                            run_id, canonical_identity, source_path, status,
                            content_hash
                        ) VALUES (?, ?, ?, 'pending', ?)
                        ON CONFLICT(run_id, canonical_identity) DO UPDATE SET
                            source_path=excluded.source_path,
                            content_hash=excluded.content_hash,
                            status='pending'
                        """,
                        (
                            run_id,
                            identity,
                            metadata.get("relative_source_path", ""),
                            metadata.get("content_hash", ""),
                        ),
                    )
            new_count = 0
            changed_count = 0
            unchanged_count = 0
            deleted_count = 0
            skipped_count = 0
            error_count = 0
            for identity, metadata in source_files_by_identity.items():
                if run_id in _cancel_requested:
                    cancelled = True
                    _cancel_requested.discard(run_id)
                    break
                if resume_run_id and identity in previously_processed:
                    if existing.get(identity, {}).get("content_hash") == metadata.get("content_hash"):
                        unchanged_count += 1
                        continue
                    previously_processed.discard(identity)
                if (new_count + changed_count + unchanged_count + skipped_count + error_count) % max(batch_size, 1) == 0:
                    connection.execute(
                        "UPDATE index_runs SET message=? WHERE run_id=?",
                        (f"Indexed batch through {metadata.get('relative_source_path', '')}.", run_id),
                    )
                previous = existing.get(identity)
                status = str(metadata.get("indexing_status", "pending"))
                if previous is None:
                    new_count += 1
                elif previous.get("content_hash") != metadata.get("content_hash"):
                    changed_count += 1
                else:
                    unchanged_count += 1
                if status == "skipped":
                    skipped_count += 1
                    connection.execute(
                        """
                        INSERT INTO index_run_errors(
                            run_id, canonical_identity, source_path, severity,
                            error_category, reason, processing_stage, detected_at,
                            retryable, diagnostic_detail
                        ) VALUES (?, ?, ?, 'warning', 'skipped', ?, 'discovery', ?, 1, ?)
                        ON CONFLICT(run_id, canonical_identity, error_category, processing_stage)
                        DO UPDATE SET reason=excluded.reason, detected_at=excluded.detected_at
                        """,
                        (
                            run_id,
                            identity,
                            metadata.get("relative_source_path", ""),
                            metadata.get("skip_reason", "Skipped source file."),
                            datetime.now(timezone.utc).isoformat(),
                            "file_size=" + str(metadata.get("file_size", 0)),
                        ),
                    )
                if status == "error":
                    error_count += 1
                    connection.execute(
                        """
                        INSERT INTO index_run_errors(
                            run_id, canonical_identity, source_path, severity,
                            error_category, reason, processing_stage, detected_at,
                            retryable, diagnostic_detail
                        ) VALUES (?, ?, ?, 'error', 'unreadable', ?, 'read', ?, 1, ?)
                        ON CONFLICT(run_id, canonical_identity, error_category, processing_stage)
                        DO UPDATE SET reason=excluded.reason, detected_at=excluded.detected_at
                        """,
                        (
                            run_id,
                            identity,
                            metadata.get("relative_source_path", ""),
                            metadata.get("error", "Unable to read source file."),
                            datetime.now(timezone.utc).isoformat(),
                            "file_type=" + str(metadata.get("file_type", "unknown")),
                        ),
                    )
                connection.execute(
                    """
                    INSERT INTO source_files(
                        canonical_identity, canonical_path, original_source_path,
                        relative_source_path, account_context, library_path,
                        file_type, classification, file_size, last_modified,
                        content_hash, discovery_status, indexing_status,
                        skip_reason, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(canonical_identity) DO UPDATE SET
                        canonical_path=excluded.canonical_path,
                        original_source_path=excluded.original_source_path,
                        relative_source_path=excluded.relative_source_path,
                        account_context=excluded.account_context,
                        library_path=excluded.library_path,
                        file_type=excluded.file_type,
                        classification=excluded.classification,
                        file_size=excluded.file_size,
                        last_modified=excluded.last_modified,
                        content_hash=excluded.content_hash,
                        discovery_status=excluded.discovery_status,
                        indexing_status=excluded.indexing_status,
                        skip_reason=excluded.skip_reason,
                        error=excluded.error
                    """,
                    (
                        identity,
                        metadata.get("canonical_path", ""),
                        metadata.get("original_source_path", ""),
                        metadata.get("relative_source_path", ""),
                        metadata.get("account_context", ""),
                        metadata.get("library_path", ""),
                        metadata.get("file_type", "unknown"),
                        metadata.get("classification", "Unclassified supporting source"),
                        int(metadata.get("file_size", 0)),
                        metadata.get("last_modified", ""),
                        metadata.get("content_hash", ""),
                        metadata.get("discovery_status", "discovered"),
                        status,
                        metadata.get("skip_reason"),
                        metadata.get("error"),
                    ),
                )
                connection.execute(
                    """
                    UPDATE index_run_files
                    SET status='completed',
                        content_hash=?,
                        processed_at=?,
                        retry_count=CASE WHEN status='pending' THEN retry_count ELSE retry_count END
                    WHERE run_id=? AND canonical_identity=?
                    """,
                    (
                        metadata.get("content_hash", ""),
                        datetime.now(timezone.utc).isoformat(),
                        run_id,
                        identity,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO index_run_checkpoints(
                        run_id, last_canonical_identity, last_source_path,
                        processed_files, pending_files, updated_at
                    ) VALUES (?, ?, ?, 1, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        last_canonical_identity=excluded.last_canonical_identity,
                        last_source_path=excluded.last_source_path,
                        processed_files=index_run_checkpoints.processed_files+1,
                        pending_files=excluded.pending_files,
                        updated_at=excluded.updated_at
                    """,
                    (
                        run_id,
                        identity,
                        metadata.get("relative_source_path", ""),
                        max(len(source_files_by_identity) - (new_count + changed_count + unchanged_count), 0),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            discovered_ids = set(source_files_by_identity)
            if cancelled:
                deleted_ids = set()
            else:
                deleted_ids = set()
                for identity in set(existing) - discovered_ids:
                    old = existing[identity]
                    canonical_path = str(old.get("canonical_path", "")).casefold()
                    root_complete = any(
                        canonical_path == str(root).casefold()
                        or canonical_path.startswith(str(root).casefold().rstrip("\\/") + "\\")
                        or canonical_path.startswith(str(root).casefold().rstrip("\\/") + "/")
                        for root in complete_roots
                    )
                    if root_complete:
                        deleted_ids.add(identity)
            deleted_count = len(deleted_ids)
            if deleted_ids:
                placeholders = ",".join("?" for _ in deleted_ids)
                connection.execute(
                    f"UPDATE source_files SET discovery_status='deleted', indexing_status='deleted' "
                    f"WHERE canonical_identity IN ({placeholders})",
                    tuple(deleted_ids),
                )
                for identity in deleted_ids:
                    relative_path = existing[identity].get("relative_source_path", "")
                    if relative_path:
                        connection.execute(
                            "DELETE FROM program_fts WHERE source_path=?",
                            (relative_path,),
                        )
                        connection.execute(
                            "DELETE FROM source_line_fts WHERE source_path=?",
                            (relative_path,),
                        )
                    connection.execute(
                        "DELETE FROM code_programs WHERE source_path = ?",
                        (relative_path,),
                    )
            if cancelled:
                pass
            elif not incremental:
                incomplete_roots = [
                    str(root)
                    for root, status in root_status.items()
                    if not isinstance(status, dict) or status.get("status") != "complete"
                ]
                if incomplete_roots:
                    for identity in deleted_ids:
                        relative_path = existing[identity].get("relative_source_path", "")
                        if relative_path:
                            connection.execute(
                                "DELETE FROM code_programs WHERE source_path=?",
                                (relative_path,),
                            )
                    for program in programs:
                        source_path = str(program.get("source_path", ""))
                        if not source_path:
                            continue
                        existing_program = connection.execute(
                            "SELECT id FROM code_programs WHERE source_path=?",
                            (source_path,),
                        ).fetchall()
                        for row in existing_program:
                            connection.execute(
                                "DELETE FROM program_vector_terms WHERE program_id=?",
                                (row["id"],),
                            )
                        connection.execute(
                            "DELETE FROM source_line_fts WHERE source_path=?",
                            (source_path,),
                        )
                        connection.execute(
                            "DELETE FROM program_fts WHERE source_path=?",
                            (source_path,),
                        )
                        connection.execute(
                            "DELETE FROM source_lines WHERE source_path=?",
                            (source_path,),
                        )
                        connection.execute(
                            "DELETE FROM program_dependencies WHERE source_path=?",
                            (source_path,),
                        )
                        connection.execute(
                            "DELETE FROM code_programs WHERE source_path=?",
                            (source_path,),
                        )
                else:
                    for table in (
                        "source_line_fts",
                        "program_fts",
                        "source_lines",
                        "dependency_graph_edges",
                        "dependency_graph_nodes",
                        "program_dependencies",
                        "program_vector_terms",
                        "dictionary_fields",
                        "universe_files",
                        "code_programs",
                    ):
                        connection.execute(f"DELETE FROM {table}")
            else:
                changed_paths = {
                    str(program.get("source_path", ""))
                    for program in programs
                    if isinstance(program, dict)
                    and str(program.get("indexing_status", "")).casefold() in {"indexed", "pending", "new", "changed"}
                }
                for source_path in changed_paths:
                    existing_program = connection.execute(
                        "SELECT id FROM code_programs WHERE source_path=?",
                        (source_path,),
                    ).fetchall()
                    for row in existing_program:
                        connection.execute(
                            "DELETE FROM program_vector_terms WHERE program_id=?",
                            (row["id"],),
                        )
                    connection.execute(
                        "DELETE FROM source_line_fts WHERE source_path=?",
                        (source_path,),
                    )
                    connection.execute(
                        "DELETE FROM program_fts WHERE source_path=?",
                        (source_path,),
                    )
                    connection.execute(
                        "DELETE FROM source_lines WHERE source_path=?",
                        (source_path,),
                    )
                    connection.execute(
                        "DELETE FROM program_dependencies WHERE source_path=?",
                        (source_path,),
                    )
                    connection.execute(
                        "DELETE FROM code_programs WHERE source_path=?",
                        (source_path,),
                    )
                for identity in deleted_ids:
                    relative_path = existing[identity].get("relative_source_path", "")
                    if relative_path:
                        connection.execute(
                            "DELETE FROM code_programs WHERE source_path = ?",
                            (relative_path,),
                        )

            indexed_documents: list[tuple[int, str]] = []
            if cancelled:
                programs = []
                files = []
            for program in programs:
                if incremental and str(program.get("indexing_status", "")).casefold() == "unchanged":
                    continue
                source_path = str(program["source_path"])
                source_text = str(program.get("_source_text", ""))
                document = _program_search_document(program, dictionary_by_file)
                metadata = {key: value for key, value in program.items() if key != "_source_text"}
                service_metadata = metadata.get("mvis_service")
                if isinstance(service_metadata, dict):
                    service_metadata.pop("endpoint", None)
                    service_metadata.pop("endpoint_status", None)
                cursor = connection.execute(
                    """
                    INSERT INTO code_programs
                        (source_path, name, program_type, purpose, source_text, metadata, search_document)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_path,
                        str(program.get("name", "")),
                        str(program.get("type", "unknown")),
                        str(program.get("purpose", "")),
                        source_text,
                        _json(metadata),
                        document,
                    ),
                )
                indexed_documents.append((int(cursor.lastrowid), document))
                connection.execute(
                    "INSERT INTO program_fts(rowid, name, source_path, purpose, search_document) VALUES (?, ?, ?, ?, ?)",
                    (cursor.lastrowid, program.get("name", ""), source_path, program.get("purpose", ""), document),
                )
                for line_number, line_text in enumerate(source_text.splitlines(), start=1):
                    line_cursor = connection.execute(
                        "INSERT INTO source_lines(source_path, line_number, line_text) VALUES (?, ?, ?)",
                        (source_path, line_number, line_text),
                    )
                    connection.execute(
                        "INSERT INTO source_line_fts(rowid, line_text, source_path, line_number) VALUES (?, ?, ?, ?)",
                        (line_cursor.lastrowid, line_text, source_path, line_number),
                    )

                dependencies = program.get("dependencies") or {}
                for file_name in dependencies.get("opened_files", []):
                    connection.execute(
                        "INSERT OR IGNORE INTO program_dependencies VALUES (?, 'file', ?, 'opens')",
                        (source_path, str(file_name)),
                    )
                for target_type, names, relationship in (
                    ("program", dependencies.get("called_programs", []), "calls"),
                    ("subroutine", dependencies.get("gosub_labels", []), "gosub"),
                ):
                    for target_name in names:
                        connection.execute(
                            "INSERT OR IGNORE INTO program_dependencies VALUES (?, ?, ?, ?)",
                            (source_path, target_type, str(target_name), relationship),
                        )
            document_terms = [
                (program_id, Counter(_vector_tokens(document)))
                for program_id, document in indexed_documents
            ]
            document_frequencies: Counter[str] = Counter()
            for _, terms in document_terms:
                document_frequencies.update(terms.keys())
            document_count = len(document_terms)
            for program_id, terms in document_terms:
                term_weights = {
                    term: (1 + math.log(frequency))
                    * (math.log((document_count + 1) / (document_frequencies[term] + 1)) + 1)
                    for term, frequency in terms.items()
                }
                norm = math.sqrt(sum(weight * weight for weight in term_weights.values()))
                connection.executemany(
                    """
                    INSERT INTO program_vector_terms(program_id, term, weight, norm)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (program_id, term, weight, norm)
                        for term, weight in term_weights.items()
                    ],
                )

            for file_entry in files:
                file_name = str(file_entry["name"])
                connection.execute(
                    """
                    INSERT INTO universe_files(name, metadata) VALUES (?, ?)
                    ON CONFLICT(name) DO UPDATE SET metadata=excluded.metadata
                    """,
                    (file_name, _json(file_entry)),
                )
                for field in file_entry.get("dictionary_fields", []):
                    connection.execute(
                        """
                        INSERT INTO dictionary_fields
                            (file_name, field_name, attribute, field_type, description, metadata)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            file_name,
                            str(field["name"]),
                            field.get("attribute"),
                            field.get("type"),
                            str(field.get("description", "")),
                            _json(field),
                        ),
                    )

            graph = inventory.get("dependency_graph", {})
            nodes = graph.get("nodes", []) if isinstance(graph, dict) else []
            edges = graph.get("edges", []) if isinstance(graph, dict) else []
            endpoint_node_ids = {
                node.get("id")
                for node in nodes
                if isinstance(node, dict) and node.get("type") == "endpoint"
            }
            for node in nodes:
                if not isinstance(node, dict) or node.get("type") == "endpoint":
                    continue
                connection.execute(
                    """
                    INSERT INTO dependency_graph_nodes(node_id, node_type, metadata) VALUES (?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        node_type=excluded.node_type,
                        metadata=excluded.metadata
                    """,
                    (node["id"], node["type"], _json(node)),
                )
            for edge in edges:
                if (
                    not isinstance(edge, dict)
                    or edge.get("type") == "exposes"
                    or edge.get("from") in endpoint_node_ids
                    or edge.get("to") in endpoint_node_ids
                ):
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO dependency_graph_edges(from_node, to_node, relationship) VALUES (?, ?, ?)",
                    (edge["from"], edge["to"], edge["type"]),
                )
            _update_dependency_analysis(
                connection,
                inventory,
                deleted_ids,
                cancelled,
                run_id,
            )
            if cancelled:
                connection.execute(
                    """
                    UPDATE index_runs SET
                        status='cancelled',
                        completed_at=?,
                        total_discovered=?,
                        total_programs=?,
                        new_files=?,
                        changed_files=?,
                        unchanged_files=?,
                        deleted_files=?,
                        skipped_files=?,
                        error_files=?,
                        message='Cancelled by request; no completion cleanup was performed.'
                    WHERE run_id=?
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(),
                        len(source_files_by_identity),
                        len(programs),
                        new_count,
                        changed_count,
                        unchanged_count,
                        0,
                        skipped_count,
                        error_count,
                        run_id,
                    ),
                )
            else:
                incomplete_roots = any(
                    not isinstance(status, dict) or status.get("status") != "complete"
                    for status in root_status.values()
                ) or not root_status
                run_status = (
                    "partial"
                    if incomplete_roots or skipped_count or error_count
                    else "completed"
                )
                dependency_state = connection.execute(
                    "SELECT status FROM dependency_analysis_state WHERE id=1"
                ).fetchone()
                if dependency_state and str(dependency_state["status"]) in {"partial", "stale"}:
                    run_status = "partial"
                connection.execute(
                """
                UPDATE index_runs SET
                    status=?,
                    completed_at=?,
                    total_discovered=?,
                    total_programs=?,
                    new_files=?,
                    changed_files=?,
                    unchanged_files=?,
                    deleted_files=?,
                    skipped_files=?,
                    error_files=?,
                    message=?
                WHERE run_id=?
                """,
                    (
                    run_status,
                    datetime.now(timezone.utc).isoformat(),
                    len(source_files_by_identity),
                    len(programs),
                    new_count,
                    changed_count,
                    unchanged_count,
                    deleted_count,
                    skipped_count,
                    error_count,
                    "Complete scan committed." if run_status == "completed" else "Partial scan committed; source coverage was incomplete.",
                    run_id,
                ),
            )
    except sqlite3.Error as exc:
        try:
            if run_id:
                with _database(path) as connection:
                    connection.execute(
                        """
                        UPDATE index_runs
                        SET status='failed',
                            completed_at=?,
                            message='Indexing failed safely; completed source records were not deleted.'
                        WHERE run_id=? AND status IN ('running','interrupted')
                        """,
                        (datetime.now(timezone.utc).isoformat(), run_id),
                    )
        except sqlite3.Error:
            pass
        logger.exception("Unable to update SQLite UniVerse source catalog")
        raise SearchIndexError("SQLite source catalog update failed.") from exc

    with _database(path) as connection:
        _schema(connection)
        state = connection.execute(
            "SELECT status FROM dependency_analysis_state WHERE id=1"
        ).fetchone()
    index_status = (
        "cancelled" if cancelled
        else "partial" if state and str(state["status"]) in {"partial", "stale"}
        else "complete" if state and str(state["status"]) == "complete"
        else "failed"
    )
    return {
        "program_count": len(programs),
        "file_count": len(files),
        "database": str(path or DEFAULT_CATALOG_PATH),
        "run_id": run_id,
        "new_files": new_count,
        "changed_files": changed_count,
        "unchanged_files": unchanged_count,
        "deleted_files": deleted_count,
        "skipped_files": skipped_count,
        "error_files": error_count,
        "cancelled": cancelled,
        "index_status": index_status,
    }


# Split a text query into normalized search tokens to support exact and semantic matching.
def _tokens(query: str) -> list[str]:
    return list(dict.fromkeys(token.casefold() for token in re.findall(r"[A-Za-z0-9_.-]+", query) if len(token) > 1))


# Convert a free-text query into weighted tokens for the TF-IDF similarity step.
def _vector_tokens(text: str) -> list[str]:
    return [token.casefold() for token in re.findall(r"[A-Za-z0-9]+", text) if len(token) > 1]


# Translate a user query into an FTS-safe SQLite expression for fast text searching.
def _fts_query(query: str) -> str:
    terms = [token.replace('"', '""') for token in _tokens(query)]
    return " AND ".join(f'"{term}"' for term in terms)


# Build a case-insensitive LIKE pattern that matches catalog identifiers and names reliably.
def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# Execute the exact catalog search over program names, fields, dependencies, and source lines.
def search_exact(query: str, limit: int, path: Path | None = None) -> list[dict[str, Any]]:
    query = query.strip()
    if not query:
        return []
    pattern = _like_pattern(query)
    results: list[dict[str, Any]] = []
    try:
        with _database(path) as connection:
            rows = connection.execute(
                """
                SELECT entity_type, source_path, name, detail
                FROM (
                    SELECT 'program' AS entity_type, source_path, name, purpose AS detail
                    FROM code_programs
                    WHERE name = ? COLLATE NOCASE OR source_path = ? COLLATE NOCASE
                       OR name LIKE ? ESCAPE '\\' COLLATE NOCASE
                       OR source_path LIKE ? ESCAPE '\\' COLLATE NOCASE
                    UNION ALL
                    SELECT 'file', '', name, '' FROM universe_files
                    WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE
                    UNION ALL
                    SELECT 'field', '', field_name, file_name FROM dictionary_fields
                    WHERE field_name LIKE ? ESCAPE '\\' COLLATE NOCASE
                    UNION ALL
                    SELECT target_type, source_path, target_name, relationship FROM program_dependencies
                    WHERE target_name LIKE ? ESCAPE '\\' COLLATE NOCASE
                )
                ORDER BY CASE WHEN name = ? COLLATE NOCASE THEN 0 ELSE 1 END, entity_type, name
                LIMIT ?
                """,
                (query, query, pattern, pattern, pattern, pattern, pattern, query, limit),
            ).fetchall()
            results.extend({
                "file": row["source_path"] or "",
                "line": 0,
                "text": f'{row["entity_type"]}: {row["name"]}' + (f' ({row["detail"]})' if row["detail"] else ""),
                "entity_type": row["entity_type"],
            } for row in rows)

            fts = _fts_query(query)
            if fts:
                line_rows = connection.execute(
                    """
                    SELECT source_lines.source_path, source_lines.line_number, source_lines.line_text
                    FROM source_line_fts
                    JOIN source_lines ON source_lines.id = source_line_fts.rowid
                    WHERE source_line_fts MATCH ?
                    ORDER BY
                        CASE WHEN instr(lower(source_lines.line_text), lower(?)) > 0 THEN 0 ELSE 1 END,
                        source_lines.source_path, source_lines.line_number
                    LIMIT ?
                    """,
                    (fts, query, limit),
                ).fetchall()
                results.extend({
                    "file": row["source_path"],
                    "line": row["line_number"],
                    "text": row["line_text"].strip(),
                    "entity_type": "program",
                } for row in line_rows if query.casefold() in row["line_text"].casefold())
    except sqlite3.Error as exc:
        logger.exception("Unable to run SQLite exact source search")
        raise SearchIndexError("SQLite exact source search failed.") from exc

    deduplicated: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for result in results:
        key = (str(result["file"]), int(result["line"]), str(result["text"]).casefold())
        if key not in seen:
            seen.add(key)
            deduplicated.append(result)
    return deduplicated[:limit]


# Score catalog rows by semantic similarity instead of exact literal matches.
def search_semantic(query: str, limit: int, path: Path | None = None) -> dict[str, Any]:
    query_terms = Counter(_vector_tokens(query))
    if not query_terms:
        return {"matches": [], "method": "SQLite TF-IDF vector retrieval over parsed source and business metadata"}
    try:
        with _database(path) as connection:
            placeholders = ",".join("?" for _ in query_terms)
            frequencies = {
                row["term"]: int(row["document_frequency"])
                for row in connection.execute(
                    f"""
                    SELECT term, COUNT(*) AS document_frequency
                    FROM program_vector_terms
                    WHERE term IN ({placeholders})
                    GROUP BY term
                    """,
                    tuple(query_terms),
                )
            }
            document_count = int(connection.execute("SELECT COUNT(*) FROM code_programs").fetchone()[0])
            query_weights = {
                term: (1 + math.log(frequency))
                * (math.log((document_count + 1) / (frequencies[term] + 1)) + 1)
                for term, frequency in query_terms.items()
                if term in frequencies
            }
            if not query_weights:
                return {
                    "matches": [],
                    "method": "SQLite TF-IDF vector retrieval over parsed source and business metadata",
                }
            query_norm = math.sqrt(sum(weight * weight for weight in query_weights.values()))
            query_values = ", ".join("(?, ?)" for _ in query_weights)
            rows = connection.execute(
                f"""
                WITH query_terms(term, weight) AS (VALUES {query_values})
                SELECT code_programs.name, code_programs.source_path, code_programs.purpose,
                       code_programs.search_document,
                       SUM(program_vector_terms.weight * query_terms.weight)
                           / (MAX(program_vector_terms.norm) * ?) AS score
                FROM query_terms
                JOIN program_vector_terms ON program_vector_terms.term = query_terms.term
                JOIN code_programs ON code_programs.id = program_vector_terms.program_id
                GROUP BY code_programs.id
                ORDER BY score DESC, code_programs.source_path COLLATE NOCASE
                LIMIT ?
                """,
                tuple(value for term, weight in query_weights.items() for value in (term, weight))
                + (query_norm, limit),
            ).fetchall()
    except sqlite3.Error as exc:
        logger.exception("Unable to run SQLite semantic source search")
        raise SearchIndexError("SQLite semantic source search failed.") from exc

    tokens = list(query_weights)
    matches = []
    for row in rows:
        document = str(row["search_document"]).casefold()
        matched_terms = [token for token in tokens if token in document]
        matches.append({
            "name": row["name"],
            "source_path": row["source_path"],
            "purpose": row["purpose"],
            "matched_terms": matched_terms,
            "score": round(float(row["score"]), 3),
            "equivalence_proven": False,
        })
    return {
        "matches": matches[:limit],
        "method": "SQLite TF-IDF vector retrieval over parsed source and business metadata",
    }
