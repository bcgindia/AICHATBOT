# SQLite-backed catalog and semantic search layer that indexes source programs and dictionary metadata.
import json
import logging
import math
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


logger = logging.getLogger(__name__)
DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / ".aichatbot" / "catalog.sqlite3"


# Raised when the catalog search layer cannot initialize or query its SQLite index safely.
class SearchIndexError(RuntimeError):
    pass


# Reports whether the SQLite-backed search index is available for catalog lookups.
def is_configured() -> bool:
    return True


# Check whether a catalog database already exists before creating or reusing it.
def catalog_exists(path: Path | None = None) -> bool:
    return (path or DEFAULT_CATALOG_PATH).expanduser().is_file()


# Open a SQLite connection to the project catalog and ensure parent folders exist.
def _connect(path: Path | None = None) -> sqlite3.Connection:
    catalog_path = (path or DEFAULT_CATALOG_PATH).expanduser().resolve()
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(catalog_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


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
def _database(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    connection = _connect(path)
    try:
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
        """
    )


# Serialize metadata into compact JSON so it can be stored in SQLite rows.
def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


# Build the searchable text blob used for FTS and exact matching across program metadata.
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
def ingest_inventory(
    inventory: dict[str, Any],
    path: Path | None = None,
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

            indexed_documents: list[tuple[int, str]] = []
            for program in programs:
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
                    "INSERT INTO universe_files(name, metadata) VALUES (?, ?)",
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
                    "INSERT INTO dependency_graph_nodes(node_id, node_type, metadata) VALUES (?, ?, ?)",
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
    except sqlite3.Error as exc:
        logger.exception("Unable to update SQLite UniVerse source catalog")
        raise SearchIndexError("SQLite source catalog update failed.") from exc

    return {"program_count": len(programs), "file_count": len(files), "database": str(path or DEFAULT_CATALOG_PATH)}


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
