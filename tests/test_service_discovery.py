# Tests catalog discovery and service lookup with mocked UniVerse metadata.
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import main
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
        self.addCleanup(self.temporary_directory.cleanup)

    # Write a UniBasic fixture into a chosen test library.
    def write_source(self, name: str, source: str, library: str = "BP") -> None:
        library_path = self.account_root / library
        library_path.mkdir(parents=True, exist_ok=True)
        (library_path / name).write_text(source, encoding="utf-8")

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
      SELECT CUSTOMER WITH DATE >= SELECT.DATE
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
            selection_logic="SELECT CUSTOMER WITH DATE >= SELECT.DATE",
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
      READ CUSTOMER.REC FROM CUSTOMER.FILE, CUSTOMER.ID ELSE RETURN
      RESPONSE = '{"data":null}'
      RETURN
END
"""
        request = main.CandidateSourceCopyRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[main.InputParameter(name="SELECT.DATE", required=True)],
            selection_logic="SELECT CUSTOMER WITH DATE >= SELECT.DATE",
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
      SELECT LEAD WITH CREATED.DATE >= SELECT.DATE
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
            selection_logic="SELECT LEAD WITH CREATED.DATE >= SELECT.DATE",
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
