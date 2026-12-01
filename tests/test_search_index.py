# Covers the SQLite catalog index and exact/semantic search behavior used by the app.
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import main
import search_index
from api.services import intelligence as intelligence_service


class SearchIndexTests(unittest.TestCase):
    # Create a disposable database path for each catalog test.
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.catalog_path = Path(self.temporary_directory.name) / "catalog.sqlite3"

    # Keep default catalog paths aligned with the application configuration.
    def test_default_catalog_path_uses_project_aichatbot_directory(self):
        project_catalog = Path(main.__file__).resolve().parent / ".aichatbot" / "catalog.sqlite3"

        self.assertEqual(main.CATALOG_PATH, project_catalog)
        self.assertEqual(search_index.DEFAULT_CATALOG_PATH, project_catalog)

    # Return a representative inventory with source, graph, and service metadata.
    @staticmethod
    def inventory(source_text="SUBROUTINE CUSTOMER.EXTRACT.BP\nOPEN CUSTOMER TO F\nSELECT CUSTOMER WITH MODIFIED.DATE > SELECT.DATE"):
        return {
            "programs": [{
                "name": "CUSTOMER.EXTRACT.BP",
                "type": "SUBROUTINE",
                "purpose": "Retrieve customer records modified after a date",
                "source_path": "BP/CUSTOMER.EXTRACT.BP",
                "search_text": "CUSTOMER SELECT MODIFIED.DATE",
                "_source_text": source_text,
                "dependencies": {
                    "opened_files": ["CUSTOMER"],
                    "called_programs": ["DATE.CONVERT"],
                    "gosub_labels": ["FILTER"],
                },
                "database_operations": {
                    "SELECT": [{"statement": "SELECT CUSTOMER WITH MODIFIED.DATE > SELECT.DATE"}],
                },
                "mvis_service": {
                    "endpoint": "/customers",
                    "http_method": "GET",
                    "inputs": ["SELECT.DATE"],
                    "outputs": ["RESPONSE"],
                },
            }],
            "files": [{
                "name": "CUSTOMER",
                "dictionary_fields": [{
                    "name": "LAST.MODIFIED",
                    "attribute": 12,
                    "type": "D",
                    "description": "Last modified date",
                }],
            }],
            "dependency_graph": {
                "nodes": [
                    {"id": "program:CUSTOMER.EXTRACT.BP", "type": "program"},
                    {"id": "file:CUSTOMER", "type": "file"},
                ],
                "edges": [{
                    "from": "program:CUSTOMER.EXTRACT.BP",
                    "to": "file:CUSTOMER",
                    "type": "opens",
                }],
            },
        }

    # Check ingestion creates the expected relational tables and graph records.
    def test_ingestion_creates_relational_catalog_and_dependency_graph(self):
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            connection.execute("CREATE TABLE service_catalog (endpoint TEXT)")

        result = search_index.ingest_inventory(self.inventory(), self.catalog_path)

        self.assertEqual(result["program_count"], 1)
        self.assertEqual(result["file_count"], 1)
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            for table in (
                "code_programs",
                "universe_files",
                "dictionary_fields",
                "program_dependencies",
                "dependency_graph_nodes",
                "dependency_graph_edges",
                "source_lines",
                "program_vector_terms",
                "program_fts",
                "source_line_fts",
            ):
                self.assertIsNotNone(connection.execute(
                    "SELECT name FROM sqlite_master WHERE name = ?", (table,)
                ).fetchone(), table)
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'service_catalog'"
            ).fetchone())
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dependency_graph_edges").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dictionary_fields").fetchone()[0], 1)
            metadata, search_document = connection.execute(
                "SELECT metadata, search_document FROM code_programs"
            ).fetchone()
            self.assertNotIn("endpoint", json.loads(metadata)["mvis_service"])
            self.assertNotIn("Endpoint: /customers", search_document)

    # Migrate endpoint paths out of catalog databases created by earlier versions.
    def test_existing_endpoint_catalog_is_removed_on_search(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            metadata, document = connection.execute(
                "SELECT metadata, search_document FROM code_programs"
            ).fetchone()
            metadata = json.loads(metadata)
            metadata["mvis_service"]["endpoint"] = "/customers"
            metadata["mvis_service"]["endpoint_status"] = "declared in scanned source"
            connection.execute(
                "UPDATE code_programs SET metadata = ?, search_document = ?",
                (json.dumps(metadata), f"{document}\nEndpoint: /customers"),
            )
            connection.execute("CREATE TABLE service_catalog (endpoint TEXT)")
            connection.execute("INSERT INTO service_catalog VALUES ('/customers')")
            connection.execute(
                "INSERT INTO dependency_graph_nodes VALUES (?, ?, ?)",
                ("endpoint:/customers", "endpoint", "{}"),
            )
            connection.execute(
                "INSERT INTO dependency_graph_edges VALUES (?, ?, ?)",
                ("program:CUSTOMER.EXTRACT.BP", "endpoint:/customers", "exposes"),
            )

        result = search_index.search_semantic("customers", 10, self.catalog_path)

        self.assertEqual(result["matches"], [])
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'service_catalog'"
            ).fetchone())
            metadata, document = connection.execute(
                "SELECT metadata, search_document FROM code_programs"
            ).fetchone()
            self.assertNotIn("endpoint", json.loads(metadata)["mvis_service"])
            self.assertNotIn("Endpoint: /customers", document)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM dependency_graph_nodes WHERE node_type = 'endpoint'"
            ).fetchone()[0], 0)

    # Find exact matches across source lines and catalog entities.
    def test_exact_search_finds_source_lines_and_catalog_identifiers(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)

        lines = search_index.search_exact("SELECT CUSTOMER", 25, self.catalog_path)
        removed_path = search_index.search_exact("/customers", 25, self.catalog_path)
        field = search_index.search_exact("LAST.MODIFIED", 25, self.catalog_path)
        dependency = search_index.search_exact("DATE.CONVERT", 25, self.catalog_path)

        self.assertTrue(any(result["line"] == 3 for result in lines))
        self.assertFalse(any(result["entity_type"] == "endpoint" for result in removed_path))
        self.assertTrue(any(result["entity_type"] == "field" for result in field))
        self.assertTrue(any(result["entity_type"] == "program" for result in dependency))

    # Require exact source terms to occur together on a matching line.
    def test_exact_source_search_excludes_lines_with_only_separate_query_terms(self):
        source_text = (
            "SUBROUTINE CUSTOMER.EXTRACT.BP\n"
            "SELECT CUSTOMER WITH MODIFIED.DATE > SELECT.DATE\n"
            "CUSTOMER.STATUS = \"A\"; SELECT ORDERS\n"
        )
        search_index.ingest_inventory(self.inventory(source_text), self.catalog_path)

        matches = search_index.search_exact("SELECT CUSTOMER", 25, self.catalog_path)
        source_matches = [result for result in matches if result["line"] > 0]

        self.assertEqual([result["line"] for result in source_matches], [2])

    # Treat underscores literally rather than as identifier separators.
    def test_exact_search_treats_identifier_underscores_literally(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)

        matches = search_index.search_exact("LAST_MODIFIED", 25, self.catalog_path)

        self.assertFalse(any(result["entity_type"] == "field" for result in matches))

    # Confirm semantic matches do not imply proven business equivalence.
    def test_semantic_search_matches_business_description_without_claiming_equivalence(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)

        result = search_index.search_semantic(
            "retrieve customer modified after date",
            10,
            self.catalog_path,
        )

        self.assertEqual(result["matches"][0]["source_path"], "BP/CUSTOMER.EXTRACT.BP")
        self.assertIn("retrieve", result["matches"][0]["matched_terms"])
        self.assertFalse(result["matches"][0]["equivalence_proven"])
        self.assertIn("TF-IDF vector", result["method"])
        self.assertGreater(result["matches"][0]["score"], 0)

    # Parse only explicit record IDs without making network calls.
    def test_record_id_interpretation_requires_explicit_identifier_without_network(self):
        self.assertEqual(
            main._interpret_record_id("Look up record ID: CUST-100"),
            "CUST-100",
        )
        with self.assertRaises(main.HTTPException) as error:
            main._interpret_record_id("Look up the most recently changed customer")
        self.assertEqual(error.exception.status_code, 422)

    # Remove stale programs and source lines when inventory is re-ingested.
    def test_reingestion_replaces_removed_programs(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)
        updated = self.inventory()
        updated["programs"] = []
        updated["files"] = []
        updated["dependency_graph"] = {"nodes": [], "edges": []}

        search_index.ingest_inventory(updated, self.catalog_path)

        with closing(sqlite3.connect(self.catalog_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM code_programs").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_line_fts").fetchone()[0], 0)

    # Ensure hybrid API search uses SQLite without overstating semantic results.
    def test_hybrid_route_uses_sqlite_and_keeps_semantic_candidates_unproven(self):
        search_index.ingest_inventory(self.inventory(), self.catalog_path)
        with patch.object(intelligence_service, "CATALOG_PATH", self.catalog_path):
            result = main.search_code_inventory(
                main.InventorySearchRequest(
                    query="retrieve customer modified after date",
                    mode="hybrid",
                )
            )

        self.assertEqual(result["search_backend"], "sqlite")
        self.assertFalse(result["exact_matches"])
        self.assertEqual(len(result["semantic_matches"]), 1)
        self.assertFalse(result["semantic_matches"][0]["equivalence_proven"])
        self.assertFalse(result["embeddings_enabled"])

    # Build the SQLite catalog from source files on the first search request.
    def test_missing_catalog_is_built_from_source_on_first_search(self):
        source_root = Path(self.temporary_directory.name) / "account"
        bp = source_root / "BP"
        bp.mkdir(parents=True)
        (bp / "CUSTOMER.EXTRACT.BP").write_text(
            "* Retrieve customer records modified after a date.\n"
            "SUBROUTINE CUSTOMER.EXTRACT.BP(SELECT.DATE)\n"
            "OPEN CUSTOMER TO F\n"
            "SELECT CUSTOMER WITH MODIFIED.DATE > SELECT.DATE\n",
            encoding="utf-8",
        )
        inventory_path = Path(self.temporary_directory.name) / "inventory.json"
        with (
            patch.object(intelligence_service, "ACCOUNT_ROOT", source_root),
            patch.object(intelligence_service, "CATALOG_PATH", self.catalog_path),
            patch.object(intelligence_service, "INVENTORY_PATH", inventory_path),
        ):
            result = main.search_code_inventory(
                main.InventorySearchRequest(
                    query="retrieve customer modified after date",
                    mode="semantic",
                )
            )

        self.assertEqual(result["search_backend"], "sqlite")
        self.assertTrue(self.catalog_path.exists())
        self.assertTrue(inventory_path.exists())
        self.assertTrue(result["semantic_matches"])


    def test_checkpoint_and_detailed_error_tables_are_available(self):
        inventory = self.inventory()
        result = search_index.ingest_inventory(inventory, self.catalog_path)
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("index_run_checkpoints", tables)
            self.assertIn("index_run_files", tables)
            self.assertIn("index_run_errors", tables)
            checkpoint = connection.execute(
                "SELECT run_id FROM index_run_checkpoints WHERE run_id=?",
                (result["run_id"],),
            ).fetchone()
            self.assertIsNotNone(checkpoint)

    def test_cancellation_is_persisted_and_never_reported_complete(self):
        run_id = "cancel-test-run"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bp = root / "BP"
            bp.mkdir()
            (bp / "FIRST.BP").write_text(
                "SUBROUTINE FIRST(RESPONSE)\nRETURN\n",
                encoding="utf-8",
            )
            (bp / "SECOND.BP").write_text(
                "SUBROUTINE SECOND(RESPONSE)\nRETURN\n",
                encoding="utf-8",
            )
            inventory = main.code_inventory.build_inventory(
                root,
                include_source_text=True,
            )
            search_index.ingest_inventory(
                inventory,
                self.catalog_path,
                incremental=False,
                run_id="existing-run",
            )
            with closing(sqlite3.connect(self.catalog_path)) as connection:
                existing_programs = connection.execute(
                    "SELECT source_path, name, purpose FROM code_programs "
                    "ORDER BY source_path"
                ).fetchall()
                existing_lines = connection.execute(
                    "SELECT source_path, line_number, line_text FROM source_lines "
                    "ORDER BY source_path, line_number"
                ).fetchall()

            def trigger_cancel(active_run_id):
                search_index._cancel_requested.add(active_run_id)

            search_index._test_cancel_hook = trigger_cancel
            try:
                result = search_index.ingest_inventory(
                    inventory,
                    self.catalog_path,
                    incremental=True,
                    run_id=run_id,
                )
            finally:
                search_index._test_cancel_hook = None

            status = search_index.get_index_status(self.catalog_path)
            self.assertTrue(result["cancelled"])
            self.assertEqual(status["status"], "cancelled")
            self.assertNotEqual(status["status"], "completed")
            with closing(sqlite3.connect(self.catalog_path)) as connection:
                deleted = connection.execute(
                    "SELECT COUNT(*) FROM source_files WHERE discovery_status='deleted'"
                ).fetchone()[0]
                after_programs = connection.execute(
                    "SELECT source_path, name, purpose FROM code_programs "
                    "ORDER BY source_path"
                ).fetchall()
                after_lines = connection.execute(
                    "SELECT source_path, line_number, line_text FROM source_lines "
                    "ORDER BY source_path, line_number"
                ).fetchall()
            self.assertEqual(deleted, 0)
            self.assertEqual(after_programs, existing_programs)
            self.assertEqual(after_lines, existing_lines)

    def test_physical_identity_keeps_same_content_in_two_directories_separate(self):
        from inventory import canonical_identity
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "ONE" / "BP"
            second = root / "TWO" / ".BP"
            first.mkdir(parents=True)
            second.mkdir(parents=True)
            first_file = first / "SAME.BP"
            second_file = second / "SAME.BP"
            first_file.write_text("SUBROUTINE SAME(RESPONSE)\nRETURN\n", encoding="utf-8")
            second_file.write_text("SUBROUTINE SAME(RESPONSE)\nRETURN\n", encoding="utf-8")
            self.assertNotEqual(canonical_identity(first_file), canonical_identity(second_file))

    def test_physical_identity_is_exact_outside_windows_and_duplicate_paths_deduplicate(self):
        from inventory import canonical_identity, iter_discovered_files
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bp = root / "BP"
            bp.mkdir()
            lower = bp / "same.BP"
            upper = bp / "SAME.BP"
            lower.write_text("SUBROUTINE LOWER(RESPONSE)\nRETURN\n", encoding="utf-8")
            upper.write_text("SUBROUTINE UPPER(RESPONSE)\nRETURN\n", encoding="utf-8")

            if os.name != "nt":
                self.assertNotEqual(
                    canonical_identity(lower),
                    canonical_identity(upper),
                )

            discovered = iter_discovered_files([root])
            duplicate_paths = [
                path for _, path in discovered
                if path.resolve() == lower.resolve() or path.resolve() == upper.resolve()
            ]
            identities = {
                canonical_identity(path)
                for path in duplicate_paths
            }
            self.assertEqual(len(identities), len(duplicate_paths))

    def test_mixed_root_scan_preserves_incomplete_and_deletes_complete_stale_records(self):
        incomplete_root = Path(self.temporary_directory.name) / "INCOMPLETE"
        complete_root = Path(self.temporary_directory.name) / "COMPLETE"
        incomplete_bp = incomplete_root / "BP"
        complete_bp = complete_root / ".BP"
        incomplete_bp.mkdir(parents=True)
        complete_bp.mkdir(parents=True)
        (incomplete_bp / "PRESERVE.BP").write_text(
            "SUBROUTINE PRESERVE(RESPONSE)\nRETURN\n",
            encoding="utf-8",
        )
        stale_complete = complete_bp / "STALE.BP"
        stale_complete.write_text(
            "SUBROUTINE STALE(RESPONSE)\nRETURN\n",
            encoding="utf-8",
        )

        initial = {
            "programs": [
                {
                    "name": "PRESERVE",
                    "type": "SUBROUTINE",
                    "purpose": "Preserved incomplete-root program",
                    "source_path": "INCOMPLETE/BP/PRESERVE.BP",
                    "search_text": "PRESERVE",
                    "_source_text": "SUBROUTINE PRESERVE(RESPONSE)\nRETURN\n",
                    "dependencies": {
                        "opened_files": [],
                        "called_programs": [],
                        "gosub_labels": [],
                    },
                    "database_operations": {},
                    "field_references": [],
                    "business_rule_candidates": [],
                    "error_handling": [],
                    "performance_signals": {},
                    "source_line_count": 2,
                },
                {
                    "name": "STALE",
                    "type": "SUBROUTINE",
                    "purpose": "Stale complete-root program",
                    "source_path": "COMPLETE/.BP/STALE.BP",
                    "search_text": "STALE",
                    "_source_text": "SUBROUTINE STALE(RESPONSE)\nRETURN\n",
                    "dependencies": {
                        "opened_files": [],
                        "called_programs": [],
                        "gosub_labels": [],
                        "record_file_bindings": {},
                    },
                    "database_operations": {},
                    "field_references": [],
                    "business_rule_candidates": [],
                    "error_handling": [],
                    "performance_signals": {},
                    "source_line_count": 2,
                },
            ],
            "files": [],
            "dependency_graph": {"nodes": [], "edges": []},
            "source_files": [
                {
                    "canonical_identity": "identity-preserve",
                    "canonical_path": str(incomplete_bp / "PRESERVE.BP"),
                    "original_source_path": str(incomplete_bp / "PRESERVE.BP"),
                    "relative_source_path": "INCOMPLETE/BP/PRESERVE.BP",
                    "account_context": "TEMP",
                    "library_path": str(incomplete_bp),
                    "file_type": "unibasic_source",
                    "classification": "Rocket U2 UniBasic program or routine",
                    "file_size": 40,
                    "last_modified": "2026-12-01T00:00:00+00:00",
                    "content_hash": "hash-preserve",
                    "discovery_status": "discovered",
                    "indexing_status": "indexed",
                },
                {
                    "canonical_identity": "identity-stale",
                    "canonical_path": str(stale_complete),
                    "original_source_path": str(stale_complete),
                    "relative_source_path": "COMPLETE/.BP/STALE.BP",
                    "account_context": "TEMP",
                    "library_path": str(complete_bp),
                    "file_type": "unibasic_source",
                    "classification": "Rocket U2 UniBasic program or routine",
                    "file_size": 40,
                    "last_modified": "2026-12-01T00:00:00+00:00",
                    "content_hash": "hash-stale",
                    "discovery_status": "discovered",
                    "indexing_status": "indexed",
                },
            ],
            "root_status": {
                str(incomplete_root): {
                    "status": "failed",
                    "discovered_libraries": 1,
                    "traversal_errors": [{"category": "permission", "path": str(incomplete_bp)}],
                },
                str(complete_root): {
                    "status": "complete",
                    "discovered_libraries": 1,
                    "traversal_errors": [],
                },
            },
        }
        search_index.ingest_inventory(initial, self.catalog_path, incremental=False)

        next_scan = {
            **initial,
            "programs": [],
            "files": [],
            "dependency_graph": {"nodes": [], "edges": []},
            "source_files": [
                item for item in initial["source_files"]
                if item["canonical_identity"] != "identity-stale"
            ],
        }
        result = search_index.ingest_inventory(
            next_scan,
            self.catalog_path,
            incremental=True,
        )

        self.assertEqual(result["deleted_files"], 1)
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            preserved = connection.execute(
                "SELECT COUNT(*) FROM code_programs WHERE source_path=?",
                ("INCOMPLETE/BP/PRESERVE.BP",),
            ).fetchone()[0]
            stale = connection.execute(
                "SELECT COUNT(*) FROM code_programs WHERE source_path=?",
                ("COMPLETE/.BP/STALE.BP",),
            ).fetchone()[0]
        self.assertEqual(preserved, 1)
        self.assertEqual(stale, 0)

    def test_full_rebuild_preserves_incomplete_root_records(self):
        incomplete_root = Path(self.temporary_directory.name) / "INCOMPLETE-REBUILD"
        complete_root = Path(self.temporary_directory.name) / "COMPLETE-REBUILD"
        incomplete_bp = incomplete_root / "BP"
        complete_bp = complete_root / "BP"
        incomplete_bp.mkdir(parents=True)
        complete_bp.mkdir(parents=True)

        def program_inventory(name: str, source_path: str, identity: str, canonical_path: Path, root_status: dict[str, object]):
            source = f"SUBROUTINE {name}(RESPONSE)\nRETURN\n"
            return {
                "programs": [{
                    "name": name,
                    "type": "SUBROUTINE",
                    "purpose": name,
                    "source_path": source_path,
                    "search_text": name,
                    "_source_text": source,
                    "dependencies": {
                        "opened_files": [],
                        "called_programs": [],
                        "gosub_labels": [],
                    },
                    "database_operations": {},
                    "field_references": [],
                    "business_rule_candidates": [],
                    "error_handling": [],
                    "performance_signals": {},
                    "source_line_count": 2,
                }],
                "files": [],
                "dependency_graph": {"nodes": [], "edges": []},
                "source_files": [{
                    "canonical_identity": identity,
                    "canonical_path": str(canonical_path),
                    "original_source_path": str(canonical_path),
                    "relative_source_path": source_path,
                    "account_context": "TEMP",
                    "library_path": str(canonical_path.parent),
                    "file_type": "unibasic_source",
                    "classification": "Rocket U2 UniBasic program or routine",
                    "file_size": len(source),
                    "last_modified": "2026-12-01T00:00:00+00:00",
                    "content_hash": "hash-" + identity,
                    "discovery_status": "discovered",
                    "indexing_status": "indexed",
                }],
                "root_status": root_status,
            }

        incomplete = program_inventory(
            "KEEP",
            "INCOMPLETE-REBUILD/BP/KEEP.BP",
            "keep-id",
            incomplete_bp / "KEEP.BP",
            {
                str(incomplete_root): {"status": "failed", "traversal_errors": [{"category": "permission"}]},
                str(complete_root): {"status": "complete", "traversal_errors": []},
            },
        )
        complete_stale = program_inventory(
            "OLD",
            "COMPLETE-REBUILD/BP/OLD.BP",
            "old-id",
            complete_bp / "OLD.BP",
            incomplete["root_status"],
        )
        initial = {
            "programs": incomplete["programs"] + complete_stale["programs"],
            "files": [],
            "dependency_graph": {"nodes": [], "edges": []},
            "source_files": incomplete["source_files"] + complete_stale["source_files"],
            "root_status": incomplete["root_status"],
        }
        search_index.ingest_inventory(initial, self.catalog_path, incremental=False)

        rebuild = {
            "programs": [],
            "files": [],
            "dependency_graph": {"nodes": [], "edges": []},
            "source_files": [incomplete["source_files"][0]],
            "root_status": incomplete["root_status"],
        }
        result = search_index.ingest_inventory(
            rebuild,
            self.catalog_path,
            incremental=False,
        )

        self.assertGreaterEqual(result["deleted_files"], 1)
        with closing(sqlite3.connect(self.catalog_path)) as connection:
            preserved = connection.execute(
                "SELECT COUNT(*) FROM code_programs WHERE source_path=?",
                ("INCOMPLETE-REBUILD/BP/KEEP.BP",),
            ).fetchone()[0]
            stale = connection.execute(
                "SELECT COUNT(*) FROM code_programs WHERE source_path=?",
                ("COMPLETE-REBUILD/BP/OLD.BP",),
            ).fetchone()[0]
        self.assertEqual(preserved, 1)
        self.assertEqual(stale, 0)

    def test_supporting_file_classification(self):
        from inventory import classify_source_file
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {
                "COMMON.INC": ("include", "COMMON.INC"),
                "CUSTOMER.DIC": ("dictionary", "CUSTOMER.DIC"),
                "service.json": ("configuration", "service.json"),
                "README.md": ("documentation", "README.md"),
                "UNKNOWN.DATA": ("unknown", "UNKNOWN.DATA"),
            }
            for filename, (_, _) in cases.items():
                path = root / filename
                path.write_text("", encoding="utf-8")
                classified = classify_source_file(path, "")
                self.assertEqual(classified["file_type"], cases[filename][0])


if __name__ == "__main__":
    unittest.main()
