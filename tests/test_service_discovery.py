# Tests catalog discovery and service lookup with mocked UniVerse metadata.
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import main
import search_index
from api.routers import services as service_routes
from api.services import catalog as catalog_service
from api.services import intelligence as intelligence_service
from api.services import service_programs


class ServiceDiscoveryTests(unittest.TestCase):
    # Create an isolated account tree for source and catalog fixtures.
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.account_root = Path(self.temporary_directory.name)
        (self.account_root / "BP").mkdir()
        self.account_root_patches = [
            patch.object(module, "ACCOUNT_ROOT", self.account_root)
            for module in (intelligence_service, service_programs)
        ]
        for account_root_patch in self.account_root_patches:
            account_root_patch.start()
            self.addCleanup(account_root_patch.stop)
        source_roots_patch = patch.object(
            service_programs,
            "source_roots",
            lambda: [self.account_root],
        )
        source_roots_patch.start()
        self.addCleanup(source_roots_patch.stop)
        self.addCleanup(self.temporary_directory.cleanup)

    # Write a UniBasic fixture into a chosen test library.
    def write_source(self, name: str, source: str, library: str = "BP") -> None:
        library_path = self.account_root / library
        library_path.mkdir(parents=True, exist_ok=True)
        (library_path / name).write_text(source, encoding="utf-8")

    @staticmethod
    def selection_scenario_source() -> str:
        return '''      SUBROUTINE CUSTOMER.GET(CUST.ID, RESPONSE)
      OPEN CONFIG.FILE TO CONFIG.F
      SELECT CONFIG.F WITH ITEM = "X" TO CONFIG.LIST
      READNEXT CONFIG.ID FROM CONFIG.LIST ELSE RETURN
      OPEN SEARCH.FILE TO SEARCH.F
      SELECT SEARCH.F WITH KEY = "X" TO SEARCH.LIST
      READNEXT SEARCH.ID FROM SEARCH.LIST ELSE RETURN
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER.FILE WITH STATUS = "A" BY CUSTOMER.ID TO CUSTOMER.LIST
      READNEXT CUSTOMER.ID FROM CUSTOMER.LIST ELSE EXIT
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUSTOMER.ID ELSE CONTINUE
      IF CUSTOMER.ID = CUST.ID THEN
         OUTPUT.FIELDS = ""
         OUTPUT.FIELDS<1> = CUSTOMER.REC<1>
         FIELD.NAMES<1> = "NAME"
         RESPONSE = '{"data":null}'
      END
      RETURN
END
'''

    @staticmethod
    def score_candidate_source(
        file_name: str = "CUSTOMER",
        method: str = "GET",
        input_name: str = "CUST.ID",
        selection: str = "CUST.ID = CUST.ID",
        output_name: str = "NAME",
        response_format: str = "Single JSON object",
        volume: str = "small",
        access: str = "read",
    ) -> str:
        lines = [
            f"      SUBROUTINE CANDIDATE({input_name}, RESPONSE)",
            f"* MVIS {method} SERVICE",
            f"      OPEN {file_name} TO F",
        ]
        selection_statement = f"      SELECT {file_name} WITH {selection}"
        if volume == "large":
            lines.extend([
                selection_statement + " TO RESULT.LIST",
                "      LOOP",
                "         READNEXT REC.ID FROM RESULT.LIST ELSE EXIT",
                "         READ REC FROM F, REC.ID ELSE CONTINUE",
                "         COUNT = COUNT + 1",
                "         MAX.RESULTS = 10000",
                "         IF COUNT >= MAX.RESULTS THEN EXIT",
                "      REPEAT",
            ])
        else:
            lines.extend([
                selection_statement,
                f"      READ REC FROM F, {input_name} ELSE RETURN",
            ])
        lines.extend([
            f"      {output_name} = REC<1>",
            f'      FIELD.NAMES<1> = "{output_name}"',
            (
                "      RESPONSE = '{\"data\":[]}'"
                if response_format == "JSON array"
                else "      RESPONSE = '{\"data\":null}'"
            ),
        ])
        if access == "write":
            lines.append("      WRITE REC ON F")
        lines.extend(["      RETURN", "END", ""])
        return "\n".join(lines)

    def test_generic_directory_discovery_supports_bp_dot_bp_dot_o_and_case(self):
        self.write_source("ONE.PROGRAM", "SUBROUTINE ONE.PROGRAM\nRETURN\n", "BP")
        self.write_source("TWO.PROGRAM", "SUBROUTINE TWO.PROGRAM\nRETURN\n", "AAA.BP")
        source_three = self.account_root / "THREE.BP"
        source_three.mkdir()
        (source_three / "THREE.PROGRAM").write_text(
            "SUBROUTINE THREE.PROGRAM\nRETURN\n",
            encoding="utf-8",
        )
        (self.account_root / "THREE.bp.O").mkdir()
        (self.account_root / "ZB").mkdir()
        (self.account_root / "ZB.O").mkdir()

        discovery = main.code_inventory.discover_source_directory_relationships(
            self.account_root
        )
        source_paths = {
            str(path).casefold()
            for path in discovery["source_directories"]
        }

        self.assertIn(str((self.account_root / "BP").resolve()).casefold(), source_paths)
        self.assertIn(str((self.account_root / "AAA.BP").resolve()).casefold(), source_paths)
        self.assertIn(str(source_three.resolve()).casefold(), source_paths)
        self.assertIn(str((self.account_root / "ZB").resolve()).casefold(), source_paths)

    def test_dot_o_missing_source_is_reported_unresolved(self):
        missing_object = self.account_root / "MISSING.BP.O"
        missing_object.mkdir()
        discovery = main.code_inventory.discover_source_directory_relationships(
            self.account_root
        )
        unresolved = [
            item["discovery_directory"]
            for item in discovery["unresolved"]
            if item["discovery_directory"].casefold().endswith("missing.bp.o")
        ]
        self.assertTrue(unresolved)

    def test_semantic_lineage_tracks_alias_assignment_and_branches(self):
        source = (
            "SUBROUTINE DYNAMIC.LINEAGE(CUST.ID)\n"
            "CUSTOMER.ID = CUST.ID\n"
            "CID = CUSTOMER.ID\n"
            "IF FLAG THEN\n"
            "CID = FIRST.VALUE\n"
            "END ELSE\n"
            "CID = SECOND.VALUE\n"
            "END\n"
            "RETURN\n"
        )
        lineage = service_programs._semantic_source_lineage(source)
        aliases = lineage["aliases"]
        self.assertIn("CUSTID", aliases)
        self.assertIn("CUSTOMERID", aliases)
        self.assertIn("CID", aliases)
        self.assertTrue(
            any(item["target"] == "CUSTOMER.ID" for item in lineage["assignments"])
        )

    def test_output_lineage_distinguishes_assignment_and_final_response(self):
        source = (
            "SUBROUTINE RESPONSE.LINEAGE(RESPONSE)\n"
            "REC.VALUE = REC<1>\n"
            "OUT.VALUE = REC.VALUE\n"
            "RESPONSE = '{\"data\":\"' : OUT.VALUE : '\"}'\n"
            "RETURN\n"
        )
        lineage = service_programs._semantic_source_lineage(source)
        self.assertTrue(lineage["response_lineage"])
        self.assertEqual(lineage["response_lineage"][0]["status"], "assigned_to_response")

    def test_dynamic_logical_file_discovery_supports_different_names_and_handles(self):
        lineage = service_programs._semantic_source_lineage(
            'SUBROUTINE GENERIC.CANDIDATE\n'
            'OPEN "ANY.CONFIG" TO LOCAL.HANDLE\n'
            'READ RECORD FROM LOCAL.HANDLE, ID\n'
        )
        file_operations = lineage["file_operations"]
        self.assertTrue(any(item["value"] == "ANY.CONFIG" for item in file_operations))
        self.assertTrue(any(item["operation"] == "OPEN" for item in file_operations))
        self.assertTrue(any(item["operation"] == "READ" for item in file_operations))

    def test_dynamic_execute_ambiguity_is_distinct_from_static_selection(self):
        lineage = service_programs._semantic_source_lineage(
            'SUBROUTINE GENERIC.EXECUTE\n'
            'FIELD.VALUE = "A"\n'
            'CMD = "SELECT ANY.FILE WITH FIELD.VALUE = ":FIELD.VALUE\n'
            'EXECUTE CMD\n'
        )
        self.assertTrue(lineage["execute_facts"])
        execution = lineage["execute_facts"][0]
        self.assertIn(execution["status"], {"executed", "executed_with_ambiguity"})
        self.assertFalse(lineage["selections"])

    def test_live_dictionary_lineage_reports_attribute_without_hardcoding_names(self):
        fake_fields = {
            "customer.id": {
                "name": "CUSTOMER_ID",
                "attribute": 0,
                "type": "D",
                "conversion_code": "",
            },
        }
        @contextmanager
        def fake_session():
            yield object()

        with (
            patch.object(service_programs, "universe_session", fake_session),
            patch.object(service_programs, "_require_file", return_value="CUSTOMER"),
            patch.object(service_programs, "_read_dictionary_fields", return_value=fake_fields),
        ):
            lineage = service_programs._live_dictionary_lineage(
                "CUSTOMER",
                ["CUSTOMER.ID"],
            )
        self.assertEqual(lineage["status"], "verified")
        self.assertEqual(lineage["fields"]["CUSTOMER.ID"]["attribute"], 0)

    def test_response_volume_and_format_change_evidence_without_hardcoded_names(self):
        metadata = {
            "name": "TEST.GET",
            "opened_files": ["CUSTOMER"],
            "input_parameters": ["CUST.ID"],
            "output_fields": {"NAME"},
            "selection_statements": ["SELECT CUSTOMER WITH CUST.ID = CUST.ID"],
            "side_effects": [],
            "called_programs": [],
        }
        source = (
            "SUBROUTINE TEST.CANDIDATE(CUST.ID)\n"
            "OPEN CUSTOMER TO F\n"
            "SELECT CUSTOMER WITH CUST.ID = CUST.ID TO CUSTOMER.LIST\n"
            "READ REC FROM F, CUST.ID ELSE RETURN\n"
            "RESPONSE = '{\"data\":null}'\n"
        )
        single = service_programs._eight_input_evidence(
            self.request(response_format="Single JSON object", expected_record_volume="Small"),
            metadata,
            source,
            True,
        )
        array = service_programs._eight_input_evidence(
            self.request(response_format="JSON array", expected_record_volume="Large"),
            metadata,
            source,
            True,
        )
        self.assertTrue(single["response_format"]["provided"])
        self.assertTrue(array["response_format"]["provided"])
        self.assertTrue(single["response_format"]["matched"])
        self.assertEqual(array["response_format"]["status"], "mismatch")
        self.assertEqual(single["expected_record_volume"]["status"], "matched")
        self.assertEqual(array["expected_record_volume"]["status"], "mismatch")

    def test_evidence_distinguishes_unsupported_missing_and_mismatched_requirements(self):
        metadata = {
            "name": "TEST.GET",
            "opened_files": ["CUSTOMER"],
            "input_parameters": ["CUST.ID"],
            "output_fields": {"NAME"},
            "selection_statements": ["SELECT CUSTOMER WITH CUST.ID = CUST.ID"],
            "side_effects": [],
            "called_programs": [],
        }
        source = (
            "SUBROUTINE TEST.GET(CUST.ID)\n"
            "OPEN CUSTOMER TO F\n"
            "SELECT CUSTOMER WITH CUST.ID = CUST.ID\n"
            "READ REC FROM F, CUST.ID ELSE RETURN\n"
            "RESPONSE = '{\"data\":null}'\n"
        )
        unsupported = service_programs._eight_input_evidence(
            self.request(
                http_method="PUT",
                response_format="XML",
                expected_record_volume="Unbounded",
            ),
            metadata,
            source,
            True,
        )
        self.assertEqual(unsupported["http_method"]["status"], "unsupported")
        self.assertEqual(unsupported["response_format"]["status"], "unsupported")
        self.assertEqual(unsupported["expected_record_volume"]["status"], "unsupported")

        missing = service_programs._eight_input_evidence(
            self.request(response_format="JSON array", expected_record_volume="Large"),
            metadata,
            source.replace(
                "READ REC FROM F, CUST.ID ELSE RETURN\n",
                "",
            ).replace(
                'RESPONSE = \'{"data":null}\'',
                "RESPONSE = NAME",
            ),
            True,
        )
        self.assertEqual(missing["response_format"]["status"], "missing_evidence")
        self.assertEqual(
            missing["expected_record_volume"]["status"],
            "missing_evidence",
        )

        mismatch = service_programs._eight_input_evidence(
            self.request(response_format="JSON array", expected_record_volume="Large"),
            metadata,
            source,
            True,
        )
        self.assertEqual(mismatch["response_format"]["status"], "mismatch")
        self.assertEqual(mismatch["expected_record_volume"]["status"], "mismatch")

    def test_selected_lineage_and_dependency_limitations_are_preserved_in_preview(self):
        source = (
            "SUBROUTINE DEPENDENT.PROGRAM(CUST.ID, RESPONSE)\n"
            "CALL CUSTOMER.CALLEE(CUST.ID)\n"
            "RETURN\n"
        )
        lineage = service_programs._semantic_source_lineage(source)
        called = [item for item in lineage["calls"] if item["kind"] == "call"]
        self.assertTrue(called)
        self.assertEqual(called[0]["target"], "CUSTOMER.CALLEE")
        self.assertEqual(called[0]["arguments"], ["CUST.ID"])

    def test_readonly_u2_helper_reports_missing_configuration_without_mutation(self):
        with patch.dict("os.environ", {}, clear=True):
            result = service_programs.verify_readonly_u2_context(["ANY.FILE"])
        self.assertFalse(result["connected"])
        self.assertFalse(result["account_configured"])
        self.assertEqual(result["mutation_operations_attempted"], [])

    def test_dynamic_mvis_context_is_reported_unavailable_without_hardcoded_evidence(self):
        context = service_programs.read_limited_mvis_mapping_context(
            "UNKNOWN.FILE",
            ["UNKNOWN.INPUT"],
            ["UNKNOWN_OUTPUT"],
            candidate_source="SUBROUTINE UNKNOWN\nOPEN UNKNOWN.FILE TO F\n",
        )
        self.assertIn(context["status"], {"unavailable", "found_partial"})
        self.assertTrue(context["mapping_identity"] is None or isinstance(context["mapping_identity"], list))

    def test_live_source_lineage_reports_actual_file_read_select_and_response_operations(self):
        lineage = service_programs._semantic_source_lineage(
            'SUBROUTINE LIVE.SOURCE(CUST.ID, SELECT.DATE, RESPONSE)\n'
            'OPEN "CUSTOMER" TO CUSTOMER.FILE\n'
            'SELECT CUSTOMER WITH CUST.ID = CUST.ID AND SELECT.DATE = SELECT.DATE\n'
            'READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN\n'
            'NAME = CUSTOMER.REC<1>\n'
            'RESPONSE = NAME\n'
        )
        operations = [
            item["operation"]
            for item in lineage["business_operations"]
            if item["kind"] == "file_operation"
        ]
        self.assertIn("OPEN", operations)
        self.assertIn("READ", operations)
        selections = [
            item for item in lineage["business_operations"]
            if item["kind"] == "selection"
        ]
        self.assertTrue(selections)
        self.assertTrue(lineage["response_lineage"])

    def test_static_selection_adapter_changes_actual_selection_predicate(self):
        source = (
            "SUBROUTINE TEST.SELECT(CUST.ID, SELECT.DATE)\n"
            "OPEN CUSTOMER TO F\n"
            "SELECT CUSTOMER WITH STATUS = \"A\"\n"
            "RETURN\n"
        )
        adapted, report = service_programs._adapt_static_selection(
            source,
            "CUSTOMER",
            "SELECT CUSTOMER WITH CUST.ID = CUST.ID AND SELECT.DATE = SELECT.DATE",
        )
        self.assertEqual(report["status"], "implemented")
        self.assertIn("SELECT CUSTOMER WITH CUST.ID = CUST.ID", adapted)
        self.assertIn("AND SELECT.DATE = SELECT.DATE", adapted)
        self.assertNotIn('STATUS = "A"', adapted)

    def test_selection_adapter_changes_only_customer_selection_and_preserves_lists(self):
        source = self.selection_scenario_source()
        adapted, report = service_programs._adapt_static_selection(
            source,
            "CUSTOMER",
            "SELECT CUSTOMER WITH CUST.ID = CUST.ID",
        )
        original_lines = source.splitlines()
        adapted_lines = adapted.splitlines()
        changed = [
            (before, after)
            for before, after in zip(original_lines, adapted_lines)
            if before != after
        ]

        self.assertEqual(report["status"], "implemented")
        self.assertEqual(len(changed), 1)
        self.assertIn("CUSTOMER.FILE WITH CUST.ID = CUST.ID", changed[0][1])
        self.assertIn("BY CUSTOMER.ID", changed[0][1])
        self.assertIn("TO CUSTOMER.LIST", changed[0][1])
        for unchanged in (
            'SELECT CONFIG.F WITH ITEM = "X" TO CONFIG.LIST',
            "READNEXT CONFIG.ID FROM CONFIG.LIST ELSE RETURN",
            'SELECT SEARCH.F WITH KEY = "X" TO SEARCH.LIST',
            "READNEXT SEARCH.ID FROM SEARCH.LIST ELSE RETURN",
            "READNEXT CUSTOMER.ID FROM CUSTOMER.LIST ELSE EXIT",
            "READ CUSTOMER.REC FROM CUSTOMER.FILE, CUSTOMER.ID ELSE CONTINUE",
            "IF CUSTOMER.ID = CUST.ID THEN",
        ):
            self.assertIn(unchanged, adapted)
        self.assertEqual(service_programs.parse_source(adapted).status, "valid")

    def test_selection_adapter_reports_unsupported_condition_without_changing_source(self):
        source = self.selection_scenario_source()
        adapted, report = service_programs._adapt_static_selection(
            source,
            "CUSTOMER",
            "SELECT CUSTOMER WITH CUST.ID >= CUST.ID",
        )

        self.assertEqual(adapted, source)
        self.assertEqual(report["status"], "unresolved")
        self.assertIn("supported explicit condition form", report["reason"])

    def test_button_one_generates_valid_candidate_preview_and_equal_download(self):
        original_source = self.selection_scenario_source()
        self.write_source("CUSTOMER.GET", original_source)
        source_path = self.account_root / "BP" / "CUSTOMER.GET"
        preview_directory = self.account_root / "previews"
        dictionary_fields = {
            "cust.id": {
                "name": "CUST.ID",
                "type": "D",
                "attribute": 0,
                "description": "",
                "conversion_code": "",
            },
            "name": {
                "name": "NAME",
                "type": "D",
                "attribute": 1,
                "description": "",
                "conversion_code": "",
            },
        }

        @contextmanager
        def fake_session():
            yield object()

        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="CUST.ID", required=True)],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/CUSTOMER.GET",
        )
        with (
            patch.object(service_programs, "universe_session", fake_session),
            patch.object(service_programs, "_require_file", return_value="CUSTOMER"),
            patch.object(service_programs, "_read_dictionary_fields", return_value=dictionary_fields),
            patch.object(service_programs, "validate_catalog_request", return_value={"status": "valid", "errors": []}),
            patch.object(service_programs, "_preview_directory", return_value=preview_directory),
        ):
            result = main.generate_from_candidate(request)
            downloaded = service_routes.download_generated_preview(
                result["preview_artifact"]["artifact_id"]
            )

        generated = result["source"]
        self.assertEqual(result["status"], "generated")
        self.assertEqual(result["parser_validation"]["status"], "valid")
        self.assertEqual(result["parser_validation"]["diagnostics"], [])
        self.assertEqual(downloaded.body.decode("utf-8"), generated)
        self.assertIn(
            "SELECT CUSTOMER.FILE WITH CUST.ID = CUST.ID BY CUSTOMER.ID TO CUSTOMER.LIST",
            generated,
        )
        self.assertIn('SELECT CONFIG.F WITH ITEM = "X" TO CONFIG.LIST', generated)
        self.assertIn('SELECT SEARCH.F WITH KEY = "X" TO SEARCH.LIST', generated)
        self.assertIn("READNEXT CUSTOMER.ID FROM CUSTOMER.LIST ELSE EXIT", generated)
        self.assertIn("READ CUSTOMER.REC FROM CUSTOMER.FILE, CUSTOMER.ID ELSE CONTINUE", generated)
        self.assertIn('FIELD.NAMES<1> = "name"', generated)
        self.assertIn("RESPONSE = '{\"data\":'", generated)
        self.assertIn("ESCAPE.FIELD:", generated)
        self.assertIn("CASE ONE.CHAR = CHAR(34)", generated)
        self.assertIn("CASE ONE.CHAR = CHAR(92)", generated)
        self.assertIn("CASE ONE.CHAR = CHAR(10)", generated)
        self.assertIn("CASE ONE.CHAR = CHAR(13)", generated)
        self.assertIn("CASE ONE.CHAR = CHAR(9)", generated)
        self.assertIn("FIELD.VALUE = ESCAPED.VALUE", generated)
        self.assertIn(
            "ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):CHAR(34)",
            generated,
        )
        self.assertIn(
            'ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"n"',
            generated,
        )
        self.assertIn(
            'ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"r"',
            generated,
        )
        self.assertIn(
            'ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"t"',
            generated,
        )
        self.assertIn("ESCAPED.VALUE = ESCAPED.VALUE:ONE.CHAR", generated)
        self.assertEqual(source_path.read_text(encoding="utf-8"), original_source)

    def test_candidate_copy_rejects_missing_business_select_before_preview(self):
        source = (
            "SUBROUTINE CUSTOMER.NO.SELECT(CUST.ID, RESPONSE)\n"
            "OPEN CUSTOMER TO CUSTOMER.FILE\n"
            "READ REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN\n"
            "RESPONSE = '{\"data\":null}'\n"
            "RETURN\n"
            "END\n"
        )
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="CUST.ID", required=True)],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/CUSTOMER.NO.SELECT",
        )
        with patch.object(service_programs, "persist_preview_artifact") as persist:
            with self.assertRaises(HTTPException) as raised:
                service_programs._copy_candidate_with_outputs(
                    source,
                    request,
                    "CUSTOMER",
                    {"name": {"name": "NAME", "type": "D", "attribute": 1}},
                )
        self.assertEqual(raised.exception.status_code, 422)
        persist.assert_not_called()

    def test_button_one_blocks_invalid_parser_result_before_preview_persistence(self):
        source = self.selection_scenario_source()
        self.write_source("CUSTOMER.GET", source)

        @contextmanager
        def fake_session():
            yield object()

        class InvalidParse:
            status = "invalid"
            diagnostics = []

        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="CUST.ID", required=True)],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/CUSTOMER.GET",
        )
        with (
            patch.object(service_programs, "universe_session", fake_session),
            patch.object(service_programs, "_require_file", return_value="CUSTOMER"),
            patch.object(
                service_programs,
                "_read_dictionary_fields",
                return_value={"name": {"name": "NAME", "type": "D", "attribute": 1}},
            ),
            patch.object(service_programs, "validate_catalog_request", return_value={"status": "valid", "errors": []}),
            patch.object(service_programs, "parse_source", return_value=InvalidParse()),
            patch.object(service_programs, "persist_preview_artifact") as persist,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.generate_from_candidate(request)

        self.assertEqual(raised.exception.status_code, 422)
        persist.assert_not_called()

    def test_rejection_validation_reports_unknown_candidate_identity(self):
        validation = service_programs._validate_rejection_inventory(
            {"unknown-canonical"},
            {"BP/UNKNOWN"},
            [{"canonical_identity": "known-canonical", "display_name": "BP/KNOWN"}],
        )
        self.assertEqual(validation["status"], "invalid")
        self.assertIn("unknown-canonical", validation["unknown"])

    # Build a valid service request with convenient per-test overrides.
    @staticmethod
    def request(**overrides):
        values = {
            "universe_file": "CUSTOMER",
            "http_method": "GET",
            "input_parameters": ["CUST.ID"],
            "selection_logic": "SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            "required_output_fields": ["NAME"],
            "data_access_intent": "Read-only",
        }
        values.update(overrides)
        return main.ServiceProgramRequest(**values)

    # Ensure only physical dictionary entries are exposed to catalog clients.
    def test_catalog_fields_lists_only_physical_data_dictionary_fields(self):
        # Provide a context-managed stand-in for the UniVerse session.
        @contextmanager
        def fake_session():
            yield object()

        dictionary_fields = {
            "order_id": {
                "name": "ORDER_ID",
                "type": "D",
                "attribute": 1,
                "description": "Order identifier",
                "conversion_code": "",
            },
            "line_amt": {
                "name": "LINE_AMT",
                "type": "V",
                "attribute": 0,
                "description": "Calculated line amount",
                "conversion_code": "",
            },
            "total": {
                "name": "TOTAL",
                "type": "I",
                "attribute": 0,
                "description": "Calculated total",
                "conversion_code": "",
            },
        }

        with (
            patch.object(catalog_service, "universe_session", fake_session),
            patch.object(catalog_service, "_require_file", return_value="ORDERS"),
            patch.object(catalog_service, "_read_dictionary_fields", return_value=dictionary_fields),
        ):
            result = main.get_catalog_fields("ORDERS")

        self.assertEqual(
            result["fields"],
            [{
                "name": "ORDER_ID",
                "type": "D",
                "attribute": 1,
                "description": "Order identifier",
                "conversion_code": "",
            }],
        )

    # Match exact business logic without requiring a declared endpoint path.
    def test_preview_artifact_persists_outside_source_and_retrieves_exact_source(self):
        source = "SUBROUTINE PREVIEW.TEST(RESPONSE)\nRETURN\n"
        with TemporaryDirectory() as preview_root:
            with patch.object(
                service_programs,
                "_preview_directory",
                return_value=Path(preview_root),
            ):
                artifact = service_programs.persist_preview_artifact(
                    source,
                    "PREVIEW.TEST",
                    {"workflow": "test", "candidate_identity": "test-id"},
                )
                retrieved = service_programs.get_preview_artifact(
                    artifact["artifact_id"]
                )

            self.assertEqual(retrieved["source"], source)
            self.assertEqual(retrieved["filename"], "PREVIEW.TEST.preview")
            self.assertTrue(retrieved["source"])
            self.assertFalse(Path(preview_root).is_relative_to(self.account_root))

    def test_eight_input_evidence_includes_weights_for_every_input(self):
        evidence = service_programs._eight_input_evidence(
            self.request(
                response_format="JSON array",
                expected_record_volume="Large",
                data_access_intent="Read-only",
            ),
            {
                "opened_files": ["CUSTOMER"],
                "input_parameters": ["CUST.ID"],
                "output_fields": {"NAME"},
                "selection_statements": ["SELECT CUSTOMER WITH CUST.ID = CUST.ID"],
                "side_effects": [],
                "called_programs": [],
            },
            "SUBROUTINE TEST(CUST.ID)\nOPEN CUSTOMER TO F\nSELECT CUSTOMER WITH CUST.ID = CUST.ID\nRETURN\n",
            True,
        )
        breakdown = evidence["eight_input_score"]["weight_breakdown"]
        self.assertEqual(
            set(breakdown),
            {
                "universe_file",
                "http_method",
                "input_parameters",
                "selection_logic",
                "required_output_fields",
                "response_format",
                "expected_record_volume",
                "data_access_intent",
            },
        )

    def test_candidate_evidence_and_content_hash_are_source_provenance(self):
        self.write_source(
            "CUSTOMER.PAGE",
            """      SUBROUTINE CUSTOMER.PAGE(CUST.ID)
      OPEN CUSTOMER TO F
      READ REC FROM F, CUST.ID
      NAME = REC<1>
      RETURN
""",
        )

        result = main._resolve_existing_service_program(
            self.request(
                response_format="JSON array",
                expected_record_volume="Large result set",
            )
        )

        candidate = result["programs"][0]
        self.assertIn("canonical_identity", candidate)
        self.assertIn("content_hash", candidate)
        self.assertIn("evidence", candidate)
        self.assertIn("response_format", candidate["evidence"])
        self.assertIn("expected_record_volume", candidate["evidence"])

    def test_eight_input_changes_rank_source_candidates_by_each_dimension(self):
        dimensions = [
            (
                "http_method",
                {"method": "GET"},
                {"method": "POST"},
                {"http_method": "POST"},
            ),
            (
                "input_parameters",
                {"input_name": "CUST.ID"},
                {"input_name": "SELECT.DATE"},
                {"input_parameters": ["SELECT.DATE"]},
            ),
            (
                "selection_logic",
                {"selection": "CUST.ID = CUST.ID"},
                {"selection": 'STATUS = "A"'},
                {"selection_logic": 'SELECT CUSTOMER WITH STATUS = "A"'},
            ),
            (
                "required_output_fields",
                {"output_name": "NAME"},
                {"output_name": "PHONE"},
                {"required_output_fields": ["PHONE"]},
            ),
            (
                "response_format",
                {"response_format": "Single JSON object"},
                {"response_format": "JSON array"},
                {"response_format": "JSON array"},
            ),
            (
                "expected_record_volume",
                {"volume": "small"},
                {"volume": "large"},
                {"expected_record_volume": "Large — tens of thousands or more"},
            ),
            (
                "data_access_intent",
                {"access": "read"},
                {"access": "write"},
                {"data_access_intent": "Write/update"},
            ),
        ]
        baseline_request = self.request(
            response_format="Single JSON object",
            expected_record_volume="Small — up to hundreds",
        )

        for dimension, matching, alternative, changed_request in dimensions:
            with self.subTest(dimension=dimension), TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "BP").mkdir()
                for candidate_name, settings in (
                    ("CANDIDATE.A", matching),
                    ("CANDIDATE.B", alternative),
                ):
                    source = self.score_candidate_source(**settings)
                    (root / "BP" / candidate_name).write_text(source, encoding="utf-8")
                with patch.object(service_programs, "source_roots", lambda: [root]):
                    before = service_programs._resolve_existing_service_program(
                        baseline_request
                    )
                    changed_values = {
                        "response_format": "Single JSON object",
                        "expected_record_volume": "Small — up to hundreds",
                    }
                    changed_values.update(changed_request)
                    after = service_programs._resolve_existing_service_program(
                        self.request(**changed_values)
                    )

                before_order = [
                    candidate["source_file"]
                    for candidate in before["programs"]
                ]
                after_order = [
                    candidate["source_file"]
                    for candidate in after["programs"]
                ]
                before_scores = {
                    candidate["source_file"]: candidate["score"]
                    for candidate in before["programs"]
                }
                after_scores = {
                    candidate["source_file"]: candidate["score"]
                    for candidate in after["programs"]
                }
                self.assertEqual(before_order[0], "CANDIDATE.A")
                self.assertEqual(after_order[0], "CANDIDATE.B")
                self.assertGreater(before_scores["CANDIDATE.A"], before_scores["CANDIDATE.B"])
                self.assertGreater(after_scores["CANDIDATE.B"], after_scores["CANDIDATE.A"])

    def test_universe_file_change_selects_the_candidate_for_that_file(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "BP").mkdir()
            customer_source = self.score_candidate_source(file_name="CUSTOMER")
            (root / "BP" / "CUSTOMER.GET").write_text(
                customer_source,
                encoding="utf-8",
            )
            (root / "BP" / "LEAD.GET").write_text(
                self.score_candidate_source(file_name="LEAD"),
                encoding="utf-8",
            )
            with patch.object(service_programs, "source_roots", lambda: [root]):
                customer = service_programs._resolve_existing_service_program(
                    self.request()
                )
                lead = service_programs._resolve_existing_service_program(
                    self.request(
                        universe_file="LEAD",
                        selection_logic="SELECT LEAD WITH CUST.ID = CUST.ID",
                    )
                )

        self.assertEqual(customer["programs"][0]["source_file"], "CUSTOMER.GET")
        self.assertEqual(lead["programs"][0]["source_file"], "LEAD.GET")
        metadata = service_programs._program_source_metadata(
            customer_source,
            "CUSTOMER.GET",
        )
        customer_evidence = service_programs._eight_input_evidence(
            self.request(selection_logic=None),
            metadata,
            customer_source,
            False,
        )
        other_file_evidence = service_programs._eight_input_evidence(
            self.request(universe_file="LEAD", selection_logic=None),
            metadata,
            customer_source,
            False,
        )
        self.assertEqual(customer_evidence["universe_file"]["status"], "matched")
        self.assertEqual(other_file_evidence["universe_file"]["status"], "mismatch")
        self.assertGreater(
            customer_evidence["eight_input_score"]["score_delta"],
            other_file_evidence["eight_input_score"]["score_delta"],
        )

    def test_openai_payload_uses_structured_specification_not_reference_source(self):
        request = main.ServiceProgramGenerationRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="CUST.ID", required=True)],
            selection_logic="SELECT CUSTOMER WITH @ID = CUST.ID",
            required_output_fields=["NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
        )
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "source": "SUBROUTINE MVIS.GEN.CUSTOMER.GET(CUST.ID, RESPONSE)\nRETURN\n",
                            }),
                        },
                    }],
                }).encode("utf-8")

        def fake_urlopen(http_request, timeout):
            captured["payload"] = json.loads(http_request.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResponse()

        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}, clear=False),
            patch.object(service_programs, "urlopen", side_effect=fake_urlopen),
        ):
            result = service_programs._generate_unibasic_source_with_openai(
                request,
                "CUSTOMER",
                {"name": {"name": "NAME", "type": "D", "attribute": 1}},
            )

        payload_text = json.dumps(captured["payload"])
        self.assertNotIn("reference_source", payload_text)
        self.assertIn("generation_specification", payload_text)
        self.assertIn("generation_boundary", payload_text)
        self.assertEqual(result["source"].splitlines()[0].strip(), "SUBROUTINE MVIS.GEN.CUSTOMER.GET(CUST.ID, RESPONSE)")

    def test_phase4_generation_audit_round_trips_in_catalog(self):
        audit = search_index.record_phase4_generation_audit(
            "test-request-1",
            workflow="button_2_openai",
            status="generated",
            questionnaire={"universe_file": "CUSTOMER"},
            candidate_list=[{"canonical_identity": "candidate-1", "display_name": "BP/CANDIDATE"}],
            rejected_candidates=[{"canonical_identity": "candidate-1", "display_name": "BP/CANDIDATE"}],
            generation_specification={"generation_boundary": ["independent"]},
            openai_status="succeeded",
            reuse_check={"status": "no_substantial_reuse", "matches": []},
            preview_artifact_id="preview-1",
            generated_source_hash="hash-1",
            parser_status="valid",
            path=self.account_root / "audit-round-trip.sqlite3",
        )
        self.assertEqual(audit["request_id"], "test-request-1")
        self.assertEqual(audit["status"], "generated")
        self.assertEqual(audit["generation_specification"]["generation_boundary"], ["independent"])

    def test_button_two_audits_all_four_rejections_and_keeps_scope_per_request(self):
        source = self.selection_scenario_source()
        for index in range(4):
            self.write_source(f"CUSTOMER.CANDIDATE.{index}", source)

        @contextmanager
        def fake_session():
            yield object()

        dictionary_fields = {
            "name": {
                "name": "NAME",
                "type": "D",
                "attribute": 1,
                "description": "",
                "conversion_code": "",
            },
        }
        audit_path = self.account_root / "audit.sqlite3"
        preview_directory = self.account_root / "previews"
        generation_request_values = {
            "universe_file": "CUSTOMER",
            "http_method": "GET",
            "input_parameters": [main.InputParameter(name="CUST.ID", required=True)],
            "selection_logic": "SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            "required_output_fields": ["NAME"],
            "response_format": "Single JSON object",
            "expected_record_volume": "Small — up to hundreds",
            "data_access_intent": "Read-only",
        }

        with (
            patch.object(service_programs, "universe_session", fake_session),
            patch.object(service_programs, "_require_file", return_value="CUSTOMER"),
            patch.object(service_programs, "_read_dictionary_fields", return_value=dictionary_fields),
            patch.object(service_programs, "validate_catalog_request", return_value={"status": "valid", "errors": []}),
            patch.object(service_programs, "_service_intelligence_report", return_value={}),
            patch.object(
                service_programs,
                "_generate_unibasic_source_with_openai",
                return_value={
                    "program_name": "CUSTOMER.NEW.SERVICE",
                    "source": "SUBROUTINE CUSTOMER.NEW.SERVICE(CUST.ID, RESPONSE)\nRETURN\nEND\n",
                },
            ) as mocked_generation,
            patch.object(
                service_programs,
                "_candidate_reuse_comparison",
                return_value={"status": "no_substantial_reuse", "matches": []},
            ),
            patch.object(
                service_programs,
                "_validate_generated_source",
                return_value={"status": "valid", "checks": [], "diagnostics": []},
            ),
            patch.object(service_programs, "_preview_directory", return_value=preview_directory),
            patch.object(search_index, "DEFAULT_CATALOG_PATH", audit_path),
        ):
            initial = service_programs._resolve_existing_service_program(self.request())
            rejected_ids = [
                candidate["canonical_identity"]
                for candidate in initial["programs"]
            ]
            self.assertEqual(len(rejected_ids), 4)

            request = main.ServiceProgramGenerationRequest(
                **generation_request_values,
                rejected_candidate_ids=rejected_ids,
            )
            result = main.generate_service_program(request)
            audit = service_programs.get_generation_audit(
                result["generation_request_id"]
            )
            fresh = service_programs._resolve_existing_service_program(self.request())

        mocked_generation.assert_called_once()
        self.assertEqual(result["status"], "generated")
        self.assertEqual(audit["candidate_list"], [])
        self.assertEqual(
            {
                item["canonical_identity"]
                for item in audit["rejected_candidates"]
            },
            set(rejected_ids),
        )
        candidate_audit = audit["generation_specification"]["candidate_audit"]
        self.assertEqual(
            {
                item["canonical_identity"]
                for item in candidate_audit["candidate_list_before_rejection"]
            },
            set(rejected_ids),
        )
        self.assertEqual(candidate_audit["remaining_eligible_candidates"], [])
        self.assertEqual(
            set(candidate_audit["rejected_canonical_identities"]),
            set(rejected_ids),
        )
        self.assertEqual(
            {candidate["canonical_identity"] for candidate in fresh["programs"]},
            set(rejected_ids),
        )

    def test_exact_selected_identity_must_match_candidate_display_name(self):
        self.write_source(
            "CUSTOMER.PAGE",
            """      SUBROUTINE CUSTOMER.PAGE(CUST.ID)
      OPEN CUSTOMER TO F
      READ REC FROM F, CUST.ID
      RESPONSE = '{"data":null}'
      RETURN
""",
        )
        resolution = main._resolve_existing_service_program(self.request())
        candidate = resolution["programs"][0]
        request_values = self.request().model_dump()
        request = main.CandidateSourceCopyRequest(
            **{
                **request_values,
                "input_parameters": [{"name": "CUST.ID", "required": True}],
                "response_format": "Single JSON object",
                "expected_record_volume": "Small",
                "selected_program": candidate["display_name"],
                "selected_candidate_identity": "incorrect-canonical-id",
            }
        )
        with (
            patch.object(service_programs, "_resolve_existing_service_program", return_value={
                "status": "reuse",
                "programs": [candidate],
            }),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.generate_from_candidate(request)
            self.assertIn(raised.exception.status_code, {422, 404})

    def test_rejected_candidate_identity_is_excluded_for_current_request_only(self):
        self.write_source(
            "CUSTOMER.PAGE",
            """      SUBROUTINE CUSTOMER.PAGE(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      RETURN
""",
        )
        initial = main._resolve_existing_service_program(self.request())
        rejected = initial["programs"][0]["canonical_identity"]

        excluded = main._resolve_existing_service_program(
            self.request(rejected_candidate_ids=[rejected])
        )
        fresh = main._resolve_existing_service_program(self.request())

        self.assertEqual(excluded["status"], "no_match")
        self.assertTrue(fresh["programs"])

    def test_exact_business_logic_requires_matching_contract_and_source_logic(self):
        self.write_source(
            "MVIS.GET.CUSTOMERS",
            """      SUBROUTINE MVIS.GET.CUSTOMERS(CUST.ID, RESPONSE)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      FIELD.NAMES<1> = "NAME"
      RETURN
""",
        )
        self.write_source(
            "CUSTOMER.PAGE",
            """      SUBROUTINE CUSTOMER.PAGE()
      CALL MVIS.GET.CUSTOMERS(CUST.ID, RESPONSE)
      RETURN
""",
        )

        result = main._resolve_existing_service_program(self.request())

        self.assertEqual(result["status"], "reuse")
        self.assertEqual(result["candidate_type"], "exact_business_logic")
        self.assertTrue(result["selection_logic_matches"])
        self.assertIn("CUSTOMER.PAGE", result["callers"])
        self.assertEqual(result["comparison_report"][0]["candidate_type"], "exact_business_logic")
        self.assertNotIn("endpoint", result)

    # Keep related but non-equivalent candidates available only for human review.
    def test_partial_candidate_includes_inspected_source_and_requires_review(self):
        source = """      SUBROUTINE CUSTOMER.LOOKUP(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH STATUS = "A"
      RETURN
"""
        self.write_source("CUSTOMER.LOOKUP", source)

        result = main._resolve_existing_service_program(self.request())

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["candidate_type"], "partial_reuse")
        self.assertEqual(result["source"], source)
        self.assertTrue(result["comparison_report"])

    # Detect output mappings from record attribute assignments in the source.
    def test_output_overlap_uses_read_record_attribute_assignments(self):
        self.write_source(
            "MVIS.DEMO.GET",
            """      SUBROUTINE MVIS.DEMO.GET(SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE ELSE RETURN
      SELECT CUSTOMER WITH DATE = SELECT.DATE
      READ CUSTOMER.REC FROM CUSTOMER.FILE, ROW.CUST.ID ELSE RETURN
      ROW.CUST.ID = CUST.ID
      DATE = CUSTOMER.REC<2>
      COUNTRY = CUSTOMER.REC<3>
      PHONE = CUSTOMER.REC<4>
      EMAIL = CUSTOMER.REC<5>
      CUSTOMER_STATUS = CUSTOMER.REC<10>
      FIELD.NAMES<1> = "CUST.ID"
      FIELD.NAMES<2> = "COUNTRY"
      RETURN
""",
        )
        request = self.request(
            input_parameters=["SELECT.DATE"],
            selection_logic="select customer with date",
            required_output_fields=[
                "CUSTOMER_ID",
                "CUSTOMER_NAME",
                "COUNTRY",
                "PHONE",
                "EMAIL",
                "CUSTOMER_STATUS",
                "DATE",
                "CUST.ID",
                "SELECT.DATE",
            ],
        )

        result = main._resolve_existing_service_program(request)

        candidate = result["programs"][0]
        self.assertEqual(candidate["matched_input_parameters"], ["SELECT.DATE"])
        self.assertEqual(
            candidate["matched_output_fields"],
            ["COUNTRY", "CUST.ID", "CUSTOMER_STATUS", "DATE(SELECT.DATE)", "EMAIL", "PHONE"],
        )
        self.assertNotIn("SELECT.DATE", candidate["matched_output_fields"])
        self.assertEqual(
            candidate["output_mappings"]["DATE"]["attribute"],
            2,
        )
        self.assertEqual(
            candidate["output_mappings"]["DATE"]["files"],
            ["CUSTOMER"],
        )

    # Adapt a candidate's projection and response to the requested object contract.
    def test_candidate_copy_maps_requested_outputs_and_builds_single_object_response(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH DATE >= SELECT.DATE
      READ CUSTOMER.REC FROM CUSTOMER.FILE, ROW.CUST.ID ELSE RETURN
      READ AUDIT.REC FROM CUSTOMER.FILE, AUDIT.ID ELSE RETURN
*     READ OLD.CUSTOMER.REC FROM CUSTOMER.FILE, OLD.CUST.ID
      OUTPUT.FIELDS = ""
      OUTPUT.FIELDS<1> = ROW.CUST.ID
      OUTPUT.FIELDS<2> = CUSTOMER.REC<1>
      OUTPUT.FIELDS<3> = CUSTOMER.REC<3>
      FIELD.NAMES<1> = "oldField"
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="SELECT.DATE", required=True)],
            selection_logic="SELECT CUSTOMER WITH DATE = SELECT.DATE",
            required_output_fields=["CUSTOMER_ID", "CUSTOMER_NAME", "COUNTRY"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )
        fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
            "country": {"name": "COUNTRY", "type": "D", "attribute": 3},
        }

        result = main._copy_candidate_with_outputs(
            source,
            request,
            "CUSTOMER",
            fields,
        )

        self.assertEqual(result["program_name"], "MVIS.DEMO.GET.PREVIEW")
        self.assertIn("OUTPUT.FIELDS<1> = ROW.CUST.ID", result["source"])
        self.assertIn("OUTPUT.FIELDS<2> = CUSTOMER.REC<1>", result["source"])
        self.assertIn("OUTPUT.FIELDS<3> = CUSTOMER.REC<3>", result["source"])
        self.assertIn('FIELD.NAMES<2> = "customerName"', result["source"])
        self.assertIn("RESPONSE = '{\"data\":'", result["source"])
        self.assertIn("RESPONSE = RESPONSE:',\"error\":null}'", result["source"])
        self.assertIn("IF TRIM(SELECT.DATE) = '' THEN", result["source"])
        self.assertNotIn("OLD.FIELD", result["source"])

    # Add an output projection when the candidate has no recognized projection block.
    def test_candidate_copy_inserts_output_fields_when_source_has_no_projection_marker(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH DATE = SELECT.DATE
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUSTOMER.ID ELSE RETURN
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="SELECT.DATE", required=True)],
            selection_logic="SELECT CUSTOMER WITH DATE = SELECT.DATE",
            required_output_fields=["CUSTOMER_ID", "CUSTOMER_NAME", "COUNTRY"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )
        fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
            "country": {"name": "COUNTRY", "type": "D", "attribute": 3},
        }

        result = main._copy_candidate_with_outputs(
            source,
            request,
            "CUSTOMER",
            fields,
        )

        self.assertIn('OUTPUT.FIELDS<1> = CUSTOMER.ID', result["source"])
        self.assertIn("OUTPUT.FIELDS<2> = CUSTOMER.REC<1>", result["source"])
        self.assertIn("OUTPUT.FIELDS<3> = CUSTOMER.REC<3>", result["source"])
        self.assertIn('FIELD.NAMES<2> = "customerName"', result["source"])
        self.assertIn("RESPONSE = '{\"data\":'", result["source"])
        self.assertNotIn('RESPONSE = \'{"data":null}\'', result["source"])

    # Replace candidate inputs and use the requested ID for direct reads.
    def test_candidate_copy_replaces_input_parameters_and_selects_read_by_requested_id(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(OLD.ID, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, OLD.ID ELSE RETURN
      READ AUDIT.REC FROM CUSTOMER.FILE, AUDIT.ID ELSE RETURN
      OUTPUT.FIELDS = ""
      OUTPUT.FIELDS<1> = AUDIT.ID
      OUTPUT.FIELDS<2> = AUDIT.REC<1>
      OUTPUT.FIELDS<3> = AUDIT.REC<3>
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[
                main.InputParameter(name="CUST.ID", required=True),
                main.InputParameter(name="SELECT.DATE", required=True),
            ],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=[
                "CUSTOMER_ID",
                "CUSTOMER_NAME",
                "COUNTRY",
                "PHONE",
            ],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )
        fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
            "country": {"name": "COUNTRY", "type": "D", "attribute": 3},
            "phone": {"name": "PHONE", "type": "D", "attribute": 4},
        }

        result = main._copy_candidate_with_outputs(
            source,
            request,
            "CUSTOMER",
            fields,
        )

        generated = result["source"]
        self.assertIn(
            "SUBROUTINE MVIS.DEMO.GET.PREVIEW(CUST.ID, SELECT.DATE, RESPONSE)",
            generated,
        )
        self.assertIn("READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN", generated)
        self.assertIn("READ AUDIT.REC FROM CUSTOMER.FILE, AUDIT.ID ELSE RETURN", generated)
        self.assertIn("OUTPUT.FIELDS<1> = CUST.ID", generated)
        self.assertIn("OUTPUT.FIELDS<2> = CUSTOMER.REC<1>", generated)
        self.assertIn("OUTPUT.FIELDS<3> = CUSTOMER.REC<3>", generated)
        self.assertIn("OUTPUT.FIELDS<4> = CUSTOMER.REC<4>", generated)
        self.assertIn('FIELD.NAMES<4> = "phone"', generated)
        self.assertIn("IF TRIM(CUST.ID) = '' THEN", generated)
        self.assertIn("IF TRIM(SELECT.DATE) = '' THEN", generated)

    # Preserve parameter names that already match the requested contract.
    def test_candidate_copy_preserves_existing_requested_parameter_names(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[
                main.InputParameter(name="CUST.ID", required=True),
                main.InputParameter(name="SELECT.DATE", required=True),
            ],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["CUSTOMER_NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )

        result = main._copy_candidate_with_outputs(
            source,
            request,
            "CUSTOMER",
            {"customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1}},
        )

        self.assertIn(
            "SUBROUTINE MVIS.DEMO.GET.PREVIEW(CUST.ID, SELECT.DATE, RESPONSE)",
            result["source"],
        )
        self.assertIn("READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN", result["source"])
        self.assertIn("IF TRIM(CUST.ID) = '' THEN", result["source"])
        self.assertIn("IF TRIM(SELECT.DATE) = '' THEN", result["source"])

    # Ensure the copied subroutine signature contains only requested parameters.
    def test_candidate_copy_signature_contains_exactly_requested_inputs(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(CUST.ID, SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN
      ROW.CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, MATCH.CUST.ID ELSE RETURN
      ROW.CUST.ID = MATCH.CUST.ID
      OUTPUT.FIELDS = ""
      OUTPUT.FIELDS<1> = ROW.CUST.ID
      OUTPUT.FIELDS<2> = CUSTOMER.REC<1>
      FIELD.NAMES<1> = "custId"
      FIELD.NAMES<2> = "customerName"
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        dictionary_fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
        }
        expected_signatures = [
            (
                ["CUST.ID", "SELECT.DATE"],
                "SUBROUTINE MVIS.DEMO.GET.PREVIEW(CUST.ID, SELECT.DATE, RESPONSE)",
            ),
            (
                ["CUST.ID"],
                "SUBROUTINE MVIS.DEMO.GET.PREVIEW(CUST.ID, RESPONSE)",
            ),
            (
                ["SELECT.DATE"],
                "SUBROUTINE MVIS.DEMO.GET.PREVIEW(SELECT.DATE, RESPONSE)",
            ),
        ]

        for input_names, expected_signature in expected_signatures:
            with self.subTest(input_names=input_names):
                request = main.CandidateSourceCopyRequest(
                    universe_file="CUSTOMER",
                    http_method="GET",
                    input_parameters=[
                        main.InputParameter(name=name, required=True)
                        for name in input_names
                    ],
                    selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
                    required_output_fields=["CUSTOMER_ID", "CUSTOMER_NAME"],
                    response_format="Single JSON object",
                    expected_record_volume="Small",
                    data_access_intent="Read-only",
                    selected_program="BP/MVIS.DEMO.GET",
                )

                result = main._copy_candidate_with_outputs(
                    source,
                    request,
                    "CUSTOMER",
                    dictionary_fields,
                )

                self.assertEqual(result["source"].splitlines()[0], expected_signature)

    # Prefer the caller's direct record ID over a value derived from another input.
    def test_candidate_copy_prefers_direct_input_read_over_derived_input_read(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(CUST.ID, SELECT.DATE, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN
      MATCH.CUST.ID = CUST.ID
      READ CUSTOMER.REC FROM CUSTOMER.FILE, MATCH.CUST.ID ELSE RETURN
      OUTPUT.FIELDS = ""
      OUTPUT.FIELDS<1> = CUSTOMER.REC<1>
      OUTPUT.FIELDS<2> = CUSTOMER.REC<3>
      OUTPUT.FIELDS<3> = CUSTOMER.REC<4>
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[
                main.InputParameter(name="CUST.ID", required=True),
                main.InputParameter(name="SELECT.DATE", required=True),
            ],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=[
                "CUSTOMER_ID",
                "CUSTOMER_NAME",
                "COUNTRY",
                "PHONE",
            ],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )
        fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
            "country": {"name": "COUNTRY", "type": "D", "attribute": 3},
            "phone": {"name": "PHONE", "type": "D", "attribute": 4},
        }

        result = main._copy_candidate_with_outputs(source, request, "CUSTOMER", fields)

        self.assertIn("OUTPUT.FIELDS<1> = CUST.ID", result["source"])
        self.assertIn("OUTPUT.FIELDS<2> = CUSTOMER.REC<1>", result["source"])
        self.assertIn("OUTPUT.FIELDS<3> = CUSTOMER.REC<3>", result["source"])
        self.assertIn("OUTPUT.FIELDS<4> = CUSTOMER.REC<4>", result["source"])

    # Replace only the output projection, not the initial response reset.
    def test_candidate_copy_replaces_projection_block_not_initial_output_reset(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(CUST.ID, RESPONSE)
      OPEN CUSTOMER TO CUSTOMER.FILE
      OUTPUT.FIELDS = ""
      FIELD.NAMES = ""
      OPEN CUSTOMER TO CUSTOMER.FILE
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      LOOP
         READNEXT OTHER.ID FROM CUSTOMER.LIST ELSE EXIT
         IF OTHER.ID = "" THEN CONTINUE
      REPEAT
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID ELSE RETURN
      GOSUB BUILD.ROW
      RETURN
BUILD.ROW:*
      OUTPUT.FIELDS = ""
      OUTPUT.FIELDS<1> = OLD.ID
      OUTPUT.FIELDS<2> = CUSTOMER.REC<1>
      FIELD.NAMES<1> = "oldId"
      FIELD.NAMES<2> = "oldName"
      RESPONSE = RESPONSE:'{'
      FOR FIELD.NO = 1 TO 2
         FIELD.VALUE = OUTPUT.FIELDS<FIELD.NO>
         GOSUB ESCAPE.FIELD
      NEXT FIELD.NO
      RESPONSE = RESPONSE:'}'
      RETURN
ESCAPE.FIELD:*
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="CUST.ID", required=True)],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["CUSTOMER_ID", "CUSTOMER_NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/MVIS.DEMO.GET",
        )
        fields = {
            "customer_id": {"name": "CUSTOMER_ID", "type": "D", "attribute": 0},
            "customer_name": {"name": "CUSTOMER_NAME", "type": "D", "attribute": 1},
        }

        result = main._copy_candidate_with_outputs(source, request, "CUSTOMER", fields)
        generated = result["source"]

        self.assertLess(
            generated.index("READ CUSTOMER.REC FROM CUSTOMER.FILE, CUST.ID"),
            generated.index("OUTPUT.FIELDS<1> = CUST.ID"),
        )
        self.assertIn("FIELD.NAMES<2> = \"customerName\"", generated)
        self.assertNotIn("OUTPUT.FIELDS<1> = OLD.ID", generated)
        self.assertNotIn('FIELD.NAMES<1> = "oldId"', generated)
        self.assertNotIn("FOR FIELD.NO = 1 TO 2", generated)

    # Build each array response item inside the loop that reads selected records.
    def test_candidate_copy_builds_array_response_inside_selected_read_loop(self):
        source = """      SUBROUTINE LEAD.EXTRACT(SELECT.DATE, RESPONSE)
      OPEN LEAD TO LEAD.FILE
      SELECT LEAD WITH CREATED.DATE = SELECT.DATE
      LOOP
         READNEXT RECORD.ID FROM SELECT.LIST ELSE EXIT
         READ LEAD.REC FROM LEAD.FILE, RECORD.ID ELSE CONTINUE
         OUTPUT.FIELDS = ""
         OUTPUT.FIELDS<1> = OLD.FIELD
         FIELD.NAMES<1> = "oldField"
         RESPONSE = '{"data":[]}'
      REPEAT
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="LEAD",
            http_method="GET",
            input_parameters=[main.InputParameter(name="SELECT.DATE", required=True)],
            selection_logic="SELECT LEAD WITH CREATED.DATE = SELECT.DATE",
            required_output_fields=["LEAD_ID"],
            response_format="JSON array",
            expected_record_volume="Small",
            data_access_intent="Read-only",
            selected_program="BP/LEAD.EXTRACT",
        )

        result = main._copy_candidate_with_outputs(
            source,
            request,
            "LEAD",
            {"lead_id": {"name": "LEAD_ID", "type": "D", "attribute": 0}},
        )

        self.assertIn("RESPONSE = '{\"data\":['", result["source"])
        self.assertIn("OUTPUT.FIELDS<1> = RECORD.ID", result["source"])
        self.assertIn("RESPONSE = RESPONSE:'],\"error\":null}'", result["source"])
        self.assertLess(
            result["source"].index("RESPONSE = '{\"data\":['"),
            result["source"].index("LOOP"),
        )
        self.assertLess(
            result["source"].index("RESPONSE = RESPONSE:'],\"error\":null}'"),
            result["source"].index("RETURN", result["source"].index("REPEAT")),
        )

    # Recommend a new implementation when no relevant source candidate exists.
    def test_no_relevant_candidate_recommends_new_implementation(self):
        result = main._resolve_existing_service_program(
            self.request(universe_file="ORDERS", selection_logic="SELECT ORDERS WITH ORDER.ID = ORDER.ID")
        )

        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["comparison_report"][0]["candidate_type"], "no_match")

    # Skip malformed program signatures without aborting the repository scan.
    def test_program_without_formal_parameters_does_not_abort_source_search(self):
        self.write_source(
            "00.NO.PARAMETERS",
            """      SUBROUTINE NO.PARAMETERS
      OPEN ORDERS TO F
      RETURN
""",
        )
        self.write_source(
            "CUSTOMER.LOOKUP",
            """      SUBROUTINE CUSTOMER.LOOKUP(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH STATUS = "A"
      RETURN
""",
        )

        result = main._resolve_existing_service_program(self.request())

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["program_name"], "CUSTOMER.LOOKUP")

    # Discover source libraries with a BP suffix at any directory depth.
    def test_discovery_searches_all_directories_with_bp_suffix(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      RETURN
"""
        self.write_source("MVIS.DEMO.GET", source, "MVIS.BP")
        self.write_source("MVIS.DEMO.GET", source, "DEMO.BP")

        result = main._resolve_existing_service_program(self.request())

        candidate_paths = {program["display_name"] for program in result["programs"]}
        self.assertIn("MVIS.BP/MVIS.DEMO.GET", candidate_paths)
        self.assertIn("DEMO.BP/MVIS.DEMO.GET", candidate_paths)

    # Return all matches from nested and non-standard BP library locations.
    def test_discovery_lists_every_match_from_nested_and_arbitrary_bp_libraries(self):
        libraries = [
            "BP",
            "ABC.BP",
            "nested/XYZ.BP",
            "BP/inner/EXTRA.BP",
            "FOURTH.BP",
            "FIFTH.BP",
            "SIXTH.BP",
        ]
        for index, library in enumerate(libraries):
            self.write_source(
                f"CUSTOMER.PROGRAM.{index}",
                f"""      SUBROUTINE CUSTOMER.PROGRAM.{index}(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH STATUS = "A"
      RETURN
""",
                library,
            )

        result = main._resolve_existing_service_program(self.request())
        candidate_paths = {program["display_name"] for program in result["programs"]}

        self.assertEqual(len(candidate_paths), len(libraries))
        self.assertIn("ABC.BP/CUSTOMER.PROGRAM.1", candidate_paths)
        self.assertIn("nested/XYZ.BP/CUSTOMER.PROGRAM.2", candidate_paths)
        nested_candidate = next(
            program for program in result["programs"]
            if program["display_name"] == "BP/inner/EXTRA.BP/CUSTOMER.PROGRAM.3"
        )
        self.assertEqual(nested_candidate["library"], "EXTRA.BP")

    # Avoid scanning the same source file more than once in nested libraries.
    def test_inventory_scans_nested_libraries_once(self):
        self.write_source(
            "NESTED.PROGRAM",
            """      SUBROUTINE NESTED.PROGRAM(CUST.ID)
      OPEN CUSTOMER TO F
      RETURN
""",
            "BP/nested/EXTRA.BP",
        )

        inventory = main.code_inventory.build_inventory(self.account_root)
        matching = [
            program for program in inventory["programs"]
            if program["name"] == "NESTED.PROGRAM"
        ]

        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["source_path"], "BP/nested/EXTRA.BP/NESTED.PROGRAM")

    # Include nested BP files in both source search and inventory results.
    def test_repository_text_search_and_inventory_include_nested_bp_libraries(self):
        source = """      SUBROUTINE MVIS.DEMO.GET(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH CUST.ID = CUST.ID
      RETURN
"""
        self.write_source("MVIS.DEMO.GET", source, "nested/DEMO.BP")

        matches = main._search_repository_sources("SELECT CUSTOMER", 25)
        inventory = main.code_inventory.build_inventory(self.account_root)

        self.assertTrue(any(match["file"] == "nested/DEMO.BP/MVIS.DEMO.GET" for match in matches))
        self.assertIn(
            "nested/DEMO.BP/MVIS.DEMO.GET",
            {program["source_path"] for program in inventory["programs"]},
        )

    # Omit endpoint paths from scanned metadata, graph nodes, and exact inventory search.
    def test_inventory_does_not_extract_or_index_endpoint_paths(self):
        self.write_source(
            "MVIS.GET.CUSTOMERS",
            """* ENDPOINT: /customers
      SUBROUTINE MVIS.GET.CUSTOMERS(CUST.ID, RESPONSE)
      OPEN CUSTOMER TO F
      RETURN
""",
        )

        inventory = main.code_inventory.build_inventory(self.account_root)
        program = inventory["programs"][0]

        self.assertNotIn("endpoint", program["mvis_service"])
        self.assertNotIn("endpoint_status", program["mvis_service"])
        self.assertFalse(any(node["type"] == "endpoint" for node in inventory["dependency_graph"]["nodes"]))
        self.assertFalse(any(
            result["entity_type"] == "endpoint"
            for result in main.code_inventory.search_exact_inventory(inventory, "/customers", 25)
        ))

    # Strip legacy endpoint metadata before returning a previously cached inventory.
    def test_read_inventory_removes_legacy_endpoint_metadata(self):
        cached_inventory = {
            "schema_version": 1,
            "programs": [{
                "mvis_service": {
                    "endpoint": "/customers",
                    "endpoint_status": "declared in scanned source",
                    "http_method": "GET",
                },
            }],
            "dependency_graph": {
                "nodes": [
                    {"id": "service:customers", "type": "mvis_service"},
                    {"id": "endpoint:/customers", "type": "endpoint"},
                ],
                "edges": [
                    {"from": "service:customers", "to": "endpoint:/customers", "type": "exposes"},
                ],
            },
            "limitations": ["MVIS endpoints are reported when declared in source."],
        }
        cache_path = self.account_root / "inventory.json"
        main.code_inventory.write_inventory(cached_inventory, cache_path)

        result = main.code_inventory.read_inventory(cache_path)

        self.assertNotIn("endpoint", result["programs"][0]["mvis_service"])
        self.assertNotIn("endpoint_status", result["programs"][0]["mvis_service"])
        self.assertEqual(
            [node["type"] for node in result["dependency_graph"]["nodes"]],
            ["mvis_service"],
        )
        self.assertEqual(result["dependency_graph"]["edges"], [])
        self.assertEqual(result["limitations"], [])

    # Match inventory entries by identifier as well as business description.
    def test_inventory_search_supports_program_identifiers_and_business_descriptions(self):
        self.write_source(
            "CUSTOMER.EXTRACT.BP",
            """* Retrieve customer records modified after a date.
      SUBROUTINE CUSTOMER.EXTRACT.BP(SELECT.DATE)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH MODIFIED.DATE > SELECT.DATE
      RETURN
""",
        )
        inventory_path_patch = patch.object(
            intelligence_service,
            "INVENTORY_PATH",
            self.account_root / "inventory.json",
        )
        inventory_path_patch.start()
        self.addCleanup(inventory_path_patch.stop)
        configured_patch = patch.object(main.search_index, "is_configured", return_value=False)

        with configured_patch:
            exact = main.search_code_inventory(
                main.InventorySearchRequest(query="CUSTOMER.EXTRACT.BP", mode="exact")
            )
            semantic = main.search_code_inventory(
                main.InventorySearchRequest(
                    query="retrieve customer modified after a date",
                    mode="semantic",
                )
            )

        self.assertTrue(any("CUSTOMER.EXTRACT.BP" in match["text"] for match in exact["exact_matches"]))
        self.assertTrue(any(
            result["source_path"] == "BP/CUSTOMER.EXTRACT.BP"
            for result in semantic["semantic_matches"]
        ))
        self.assertEqual(exact["search_backend"], "local-json")
        self.assertFalse(semantic["embeddings_enabled"])

    # Reject generation when the selection names a different file.
    def test_mismatched_select_file_blocks_generation_path(self):
        result = main._resolve_existing_service_program(
            self.request(selection_logic="SELECT ORDERS WITH ORDER.ID = ORDER.ID")
        )

        self.assertEqual(result["status"], "invalid_requirement")
        self.assertEqual(result["comparison_report"][0]["candidate_type"], "invalid_requirement")

    # Label static access-path assessments as hypotheses, not measured plans.
    def test_performance_report_labels_access_plans_as_hypotheses(self):
        request = main.IntelligenceRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            selection_logic="SELECT CUSTOMER WITH @ID = CUST.ID",
        )

        report = main._service_intelligence_report(request, {}, {"programs": []})
        performance = report["performance_engine"]

        self.assertEqual(
            performance["stages"]["execution_plan_analysis"]["preferred_strategy"],
            "direct-read-candidate",
        )
        self.assertEqual(performance["stages"]["execution_plan_analysis"]["status"], "hypothesis")
        self.assertIn("Unknown", performance["stages"]["execution_plan_analysis"]["cost_estimate"])
        self.assertFalse(performance["stages"]["benchmarking"]["available"])

    # Avoid asserting index use when dictionary metadata cannot prove it.
    def test_non_key_selection_plan_does_not_claim_index_usage(self):
        request = main.IntelligenceRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            selection_logic="SELECT CUSTOMER WITH MODIFIED.DATE = SELECT.DATE",
        )

        report = main._service_intelligence_report(
            request,
            {
                "modified.date": {
                    "name": "MODIFIED.DATE",
                    "type": "D",
                    "attribute": 12,
                },
            },
            {"programs": []},
        )
        plan = report["performance_engine"]["stages"]["execution_plan_analysis"]

        self.assertEqual(plan["preferred_strategy"], "SELECT-candidate")
        self.assertIn("index", " ".join(plan["alternatives"]).casefold())
        self.assertNotIn("index used", str(plan).casefold())

    # Require explicit confirmation before generating from a partial candidate.
    def test_generation_from_partial_candidate_requires_explicit_confirmation(self):
        self.write_source(
            "CUSTOMER.LOOKUP",
            """      SUBROUTINE CUSTOMER.LOOKUP(CUST.ID)
      OPEN CUSTOMER TO F
      SELECT CUSTOMER WITH STATUS = "A"
      RETURN
""",
        )
        request_values = self.request().model_dump()
        request_values["input_parameters"] = [{"name": "CUST.ID", "required": True}]
        request_values.pop("response_format", None)
        request_values.pop("expected_record_volume", None)
        request = main.ServiceProgramGenerationRequest(
            **request_values,
            response_format="JSON object",
            expected_record_volume="Small",
            allow_new_implementation=False,
        )

        # Provide a context-managed stand-in for the UniVerse session.
        @contextmanager
        def fake_session():
            yield object()

        with (
            patch.object(service_programs, "validate_catalog_request", return_value={"status": "valid", "errors": []}),
            patch.object(service_programs, "universe_session", fake_session),
            patch.object(service_programs, "_require_file", side_effect=lambda _session, name: name),
            patch.object(service_programs, "_read_dictionary_fields", return_value={}),
            patch.object(
                service_programs,
                "_preview_directory",
                return_value=self.account_root / "previews",
            ),
            patch.object(
                service_programs,
                "_generate_unibasic_source_with_openai",
                return_value={"program_name": "MVIS.GEN.CUSTOMER.POST", "source": "SUBROUTINE GENERATED"},
            ),
            patch.object(service_programs, "_generated_service_artifacts", return_value={}),
        ):
            with self.assertRaises(HTTPException) as raised:
                main.generate_service_program(request)
            self.assertEqual(raised.exception.status_code, 409)

            generated = main.generate_service_program(
                request.model_copy(update={"allow_new_implementation": True})
            )
            self.assertEqual(generated["status"], "generated")
            self.assertEqual(
                generated["performance_report"]["performance_engine"]["stages"][
                    "execution_plan_analysis"
                ]["status"],
                "hypothesis",
            )


if __name__ == "__main__":
    unittest.main()
