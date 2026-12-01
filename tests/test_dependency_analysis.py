import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import inventory
import main
import search_index


class TestDependencyAnalysis:
    def setup_method(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.catalog = self.base / "catalog.sqlite3"
        self.account = self.base / "account"
        self.bp = self.account / "BP"
        self.bp.mkdir(parents=True)

    def teardown_method(self):
        self.temporary_directory.cleanup()

    def write(self, name, source, directory=None):
        target_directory = directory or self.bp
        target_directory.mkdir(parents=True, exist_ok=True)
        target = target_directory / name
        target.write_text(source, encoding="utf-8")
        return target

    def build(self, roots=None, incremental=False, existing_inventory=None):
        return inventory.build_inventory(
            self.account,
            include_source_text=True,
            existing_inventory=existing_inventory,
            incremental=incremental,
            source_roots=roots or [self.account],
        )

    def analysis_rows(self):
        with closing(sqlite3.connect(self.catalog)) as connection:
            return connection.execute(
                """
                SELECT canonical_identity, source_path, content_hash,
                       parse_status, analysis_json
                FROM dependency_program_analysis
                ORDER BY source_path
                """
            ).fetchall()

    def edge_rows(self, relationship=None):
        with closing(sqlite3.connect(self.catalog)) as connection:
            if relationship:
                return connection.execute(
                    """
                    SELECT relationship, source_path, source_hash, evidence,
                           location_json, confidence, resolution_status, details_json
                    FROM dependency_analysis_edges
                    WHERE relationship=?
                    ORDER BY source_path, evidence
                    """,
                    (relationship,),
                ).fetchall()
            return connection.execute(
                """
                SELECT relationship, source_path, source_hash, evidence,
                       location_json, confidence, resolution_status, details_json
                FROM dependency_analysis_edges
                ORDER BY source_path, relationship
                """
            ).fetchall()

    def test_ingestion_builds_evidence_graph_and_bounded_queries(self):
        self.write(
            "A.BP",
            "SUBROUTINE A(INPUT, OUTPUT)\n"
            "CALL B(INPUT, OUTPUT) RETURNING RESULT\n"
            "GOSUB LOCAL\n"
            "LOCAL:\n"
            "OPEN \"CUSTOMER\" TO F\n"
            "READ REC FROM F, INPUT ELSE RETURN\n"
            "SELECT CUSTOMER WITH STATUS = \"A\" TO LIST\n"
            "IF INPUT = \"\" THEN RETURN\n"
            "END\n"
            "RETURN OUTPUT\n",
        )
        self.write(
            "B.BP",
            "SUBROUTINE B(INPUT, OUTPUT)\n"
            "OUTPUT = INPUT\n"
            "CALL A(INPUT, OUTPUT)\n"
            "RETURN OUTPUT\n",
        )
        self.write(
            "DYNAMIC.BP",
            "SUBROUTINE DYNAMIC(INPUT, OUTPUT)\n"
            "EQUATE TARGET TO \"B\"\n"
            "CALL @TARGET(INPUT, OUTPUT)\n"
            "RETURN\n",
        )
        self.write("COMMON.DEFS.INC", "* Shared definitions\n")
        self.write(
            "INCLUDE.BP",
            "SUBROUTINE INCLUDE.PROGRAM\n$INCLUDE COMMON.DEFS.INC\nRETURN\n",
        )
        built = self.build()

        result = search_index.ingest_inventory(built, self.catalog, incremental=True)

        assert result["program_count"] == 4
        status = search_index.get_dependency_analysis_status(self.catalog)
        assert status["status"] == "partial"
        assert status["program_count"] == 4

        calls = self.edge_rows("calls")
        dynamic = [
            row for row in calls
            if "CALL @TARGET" in row[3]
        ]
        assert len(dynamic) == 1
        assert dynamic[0][5] == "inferred"
        assert dynamic[0][6] == "inferred"
        assert json.loads(dynamic[0][4])["line"] == 3
        assert len(self.edge_rows("data_flow")) >= 2
        assert self.edge_rows("accesses_file")
        assert self.edge_rows("selects_by")
        assert self.edge_rows("includes")
        assert self.edge_rows("returns_into")
        assert self.edge_rows("writes_parameter")
        assert self.edge_rows("contains_control_flow")
        assert any(row[6] == "resolved" for row in self.edge_rows("gosub"))

        direct = search_index.get_program_dependency_graph(
            "A",
            direction="dependencies",
            depth=1,
            path=self.catalog,
        )
        assert any(edge["relationship"] == "calls" for edge in direct["edges"])
        reverse = search_index.get_program_dependency_graph(
            "B",
            direction="dependents",
            depth=1,
            path=self.catalog,
        )
        assert any(edge["relationship"] == "calls" for edge in reverse["edges"])

        trace = search_index.trace_dependency_workflow("A", "B", path=self.catalog)
        assert len(trace["paths"]) == 1
        cycles = search_index.get_dependency_cycles(path=self.catalog)
        assert cycles["count"] == 1
        assert {node["name"] for node in cycles["cycles"][0]["programs"]} == {"A", "B"}

    def test_incremental_parse_cache_skips_unchanged_and_reprocesses_changed_sources(self):
        source = self.write(
            "CACHE.BP",
            "SUBROUTINE CACHE\nCALL TARGET\nRETURN\n",
        )
        built = self.build()
        search_index.ingest_inventory(built, self.catalog, incremental=True)
        first = self.analysis_rows()[0]

        with patch.object(search_index, "analyze_source", side_effect=AssertionError("reparsed")):
            unchanged = self.build(existing_inventory=built, incremental=True)
            search_index.ingest_inventory(unchanged, self.catalog, incremental=True)

        assert self.analysis_rows()[0][2] == first[2]
        assert self.analysis_rows()[0][4] == first[4]

        source.write_text(
            "SUBROUTINE CACHE\nCALL UPDATED.TARGET\nRETURN\n",
            encoding="utf-8",
        )
        changed = self.build(existing_inventory=built, incremental=True)
        search_index.ingest_inventory(changed, self.catalog, incremental=True)
        updated = self.analysis_rows()[0]
        assert updated[2] != first[2]
        parsed = json.loads(updated[4])
        assert parsed["facts"]["calls"][0]["value"] == "UPDATED.TARGET"

    def test_incomplete_root_preserves_analysis_while_complete_root_prunes_stale_analysis(self):
        first_root = self.base / "FIRST"
        second_root = self.base / "SECOND"
        first_file = self.write(
            "KEEP.BP",
            "SUBROUTINE KEEP\nCALL FIRST.TARGET\nRETURN\n",
            first_root / "BP",
        )
        second_file = self.write(
            "REMOVE.BP",
            "SUBROUTINE REMOVE\nCALL SECOND.TARGET\nRETURN\n",
            second_root / ".BP",
        )
        initial = self.build([first_root, second_root])
        search_index.ingest_inventory(initial, self.catalog, incremental=True)
        first_identity = next(
            item["canonical_identity"]
            for item in initial["source_files"]
            if item["relative_source_path"].endswith("KEEP.BP")
        )
        second_identity = next(
            item["canonical_identity"]
            for item in initial["source_files"]
            if item["relative_source_path"].endswith("REMOVE.BP")
        )
        first_file.unlink()
        second_file.unlink()
        mixed = self.build([first_root, second_root])
        mixed["root_status"][str(first_root.resolve())]["status"] = "failed"

        search_index.ingest_inventory(mixed, self.catalog, incremental=True)

        rows = {row[0] for row in self.analysis_rows()}
        assert first_identity in rows
        assert second_identity not in rows
        assert search_index.get_dependency_analysis_status(self.catalog)["status"] == "partial"

    def test_full_rebuild_preserves_incomplete_root_analysis_and_deletes_complete_root_stale(self):
        incomplete_root = self.base / "INCOMPLETE"
        complete_root = self.base / "COMPLETE"
        preserved = self.write(
            "PRESERVE.BP",
            "SUBROUTINE PRESERVE\nCALL OLD.TARGET\nRETURN\n",
            incomplete_root / "BP",
        )
        stale = self.write(
            "STALE.BP",
            "SUBROUTINE STALE\nCALL OLD.TARGET\nRETURN\n",
            complete_root / "BP",
        )
        initial = self.build([incomplete_root, complete_root])
        search_index.ingest_inventory(initial, self.catalog, incremental=False)
        preserved_identity = next(
            item["canonical_identity"]
            for item in initial["source_files"]
            if item["relative_source_path"].endswith("PRESERVE.BP")
        )
        stale.unlink()
        rebuilt = self.build([incomplete_root, complete_root])
        rebuilt["root_status"][str(incomplete_root.resolve())]["status"] = "failed"

        search_index.ingest_inventory(rebuilt, self.catalog, incremental=False)

        rows = {row[0] for row in self.analysis_rows()}
        assert preserved_identity in rows
        assert not any(row[1].endswith("STALE.BP") for row in self.analysis_rows())

    def test_active_cancellation_marks_graph_stale_without_replacing_prior_evidence(self):
        source = self.write(
            "CANCEL.BP",
            "SUBROUTINE CANCEL\nCALL ORIGINAL\nRETURN\n",
        )
        initial = self.build()
        search_index.ingest_inventory(initial, self.catalog, incremental=True, run_id="before-cancel")
        prior_analysis = self.analysis_rows()[0]
        prior_edges = self.edge_rows()

        source.write_text(
            "SUBROUTINE CANCEL\nCALL MODIFIED\nRETURN\n",
            encoding="utf-8",
        )
        changed = self.build(existing_inventory=initial, incremental=True)
        search_index._test_cancel_hook = lambda run_id: search_index._cancel_requested.add(run_id)
        try:
            result = search_index.ingest_inventory(
                changed,
                self.catalog,
                incremental=True,
                run_id="cancelled-run",
            )
        finally:
            search_index._test_cancel_hook = None
            search_index._cancel_requested.discard("cancelled-run")

        assert result["cancelled"]
        assert search_index.get_dependency_analysis_status(self.catalog)["status"] == "stale"
        assert self.analysis_rows()[0][2:] == prior_analysis[2:]
        assert self.edge_rows() == prior_edges

    def test_ambiguous_static_call_is_not_reported_as_resolved(self):
        self.write(
            "CALLER.BP",
            "SUBROUTINE CALLER\nCALL DUPLICATE\nRETURN\n",
        )
        self.write("ONE.BP", "SUBROUTINE DUPLICATE\nRETURN\n")
        self.write("TWO.BP", "SUBROUTINE DUPLICATE\nRETURN\n", self.bp / "ALT")
        built = self.build()
        search_index.ingest_inventory(built, self.catalog)

        call = self.edge_rows("calls")[0]
        assert call[6] == "ambiguous"
        assert search_index.get_dependency_analysis_status(self.catalog)["status"] == "complete"

    def test_malformed_source_keeps_diagnostics_without_confirming_invalid_file_access(self):
        self.write(
            "MALFORMED.BP",
            'SUBROUTINE MALFORMED\nOPEN "CUSTOMER TO CUSTOMER.F\nCALL UNKNOWN\n',
        )
        search_index.ingest_inventory(self.build(), self.catalog)

        analysis = json.loads(self.analysis_rows()[0][4])
        assert analysis["parse_status"] == "invalid"
        assert any(
            item["code"] == "MALFORMED_OPEN_STATEMENT"
            for item in analysis["diagnostics"]
        )
        assert any(
            item["status"] == "invalid"
            for item in analysis["facts"]["invalid_facts"]
        )
        assert not self.edge_rows("accesses_file")
        call = self.edge_rows("calls")[0]
        assert call[6] == "unresolved"
        assert search_index.get_dependency_analysis_status(self.catalog)["status"] == "partial"

    def test_indexes_one_thousand_programs_and_resolves_call_cycles(self):
        for number in range(1000):
            target = f"PROGRAM{(number + 1) % 1000:04d}"
            name = f"PROGRAM{number:04d}"
            self.write(
                f"{name}.BP",
                f"SUBROUTINE {name}\nCALL {target}\nRETURN\n",
            )
        built = self.build()

        result = search_index.ingest_inventory(
            built,
            self.catalog,
            incremental=True,
            batch_size=100,
        )

        assert result["program_count"] == 1000
        assert search_index.get_dependency_analysis_status(self.catalog)["program_count"] == 1000
        cycles = search_index.get_dependency_cycles(limit=10, path=self.catalog)
        assert cycles["count"] == 1
        assert len(cycles["cycles"][0]["programs"]) == 1000

    def test_graph_scope_tracks_configured_roots_without_deleting_other_root_cache(self):
        first_root = self.base / "OLD-ACCOUNT"
        second_root = self.base / "CURRENT-ACCOUNT"
        self.write("ALPHA.BP", "SUBROUTINE ALPHA\nCALL OLD.TARGET\n", first_root / "BP")
        self.write("BETA.BP", "SUBROUTINE BETA\nCALL NEW.TARGET\n", second_root / "BP")

        first = self.build([first_root])
        search_index.ingest_inventory(first, self.catalog, incremental=True)
        current = self.build([second_root])
        search_index.ingest_inventory(current, self.catalog, incremental=True)

        status = search_index.get_dependency_analysis_status(self.catalog)
        assert status["program_count"] == 1
        assert len(status["programs"]) == 1
        assert len(self.analysis_rows()) == 2
        try:
            search_index.get_program_dependency_graph("ALPHA", path=self.catalog)
        except KeyError:
            pass
        else:
            raise AssertionError("A prior source root leaked into the active dependency graph.")

    def test_dependency_routes_are_registered_with_bounded_query_parameters(self):
        paths = main.app.openapi()["paths"]
        assert "/intelligence/dependencies/status" in paths
        assert "/intelligence/dependencies" in paths
        assert "/intelligence/dependencies/trace" in paths
        assert "/intelligence/dependencies/cycles" in paths
