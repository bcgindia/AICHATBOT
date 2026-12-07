# Confirms governance templates reject unsafe writes and pick the correct read-only template.
import unittest
from unittest.mock import patch
from contextlib import nullcontext

import main
import service_templates


class ServiceTemplateTests(unittest.TestCase):
    # MVIS.POC is the only generation base and no template catalog remains.
    def test_old_template_catalog_is_removed(self):
        self.assertFalse(hasattr(service_templates, "SERVICE_TEMPLATES"))
        self.assertFalse(hasattr(service_templates, "choose_template"))
        self.assertFalse(hasattr(service_templates, "get_template"))

    def test_button_1_direct_mvis_poc_path_uses_latest_values_and_persists_preview(self):
        from api.services import service_programs

        request = main.CandidateSourceCopyRequest(
            universe_file="ORDERS",
            http_method="POST",
            input_parameters=[
                main.InputParameter(name="ORDER_ID", required=True, sample_value="ORDER-ID"),
            ],
            selection_logic="SELECT ORDERS WITH @ID = ORDER_ID",
            required_output_fields=["PHONE", "COUNTRY"],
            response_format="JSON array",
            expected_record_volume="Large — tens of thousands or more",
            data_access_intent="no database updates",
            selected_program="__MVIS_POC_LOCAL_GENERATION__",
        )
        fields = {
            "order_id": {"name": "@ID", "type": "ID", "attribute": 0, "conversion_code": ""},
            "phone": {"name": "PHONE", "type": "D", "attribute": 3, "conversion_code": ""},
            "country": {"name": "COUNTRY", "type": "D", "attribute": 4, "conversion_code": ""},
        }

        with (
            patch.object(service_programs, "validate_catalog_request", return_value={"status": "valid", "errors": []}),
            patch.object(service_programs, "universe_session", return_value=nullcontext(object())),
            patch.object(service_programs, "_require_file", return_value="ORDERS"),
            patch.object(service_programs, "_read_dictionary_fields", return_value=fields),
        ):
            result = service_programs.generate_from_candidate(request)

        self.assertEqual(result["status"], "generated")
        self.assertEqual(result["generation_provider"], "mvis-poc-local")
        self.assertIn("Target U2 file: ORDERS", result["source"])
        self.assertIn("HTTP method: POST", result["source"])
        self.assertIn("ORDER_ID", result["source"])
        self.assertIn("PHONE", result["source"])
        self.assertIn("COUNTRY", result["source"])
        self.assertIn("MVIS.POC", result["source"])
        self.assertEqual(result["generation_summary"]["target_u2_file"], "ORDERS")
        self.assertEqual(result["generation_summary"]["generated_input_parameters"], ["ORDER_ID"])
        self.assertEqual(
            result["generation_summary"]["generated_output_parameters"],
            ["PHONE", "COUNTRY"],
        )
        artifact = service_programs.get_preview_artifact(
            result["preview_artifact"]["artifact_id"]
        )
        self.assertEqual(artifact["source"], result["source"])

    # Block writes and report missing input checks in generated source.
    def test_read_only_validator_blocks_mutation_and_checks_standard_patterns(self):
        source = """      SUBROUTINE MVIS.TEST(CUST.ID, RESPONSE)
      OPEN CUSTOMER TO DATA.FILE ELSE
         RETURN
      END
      READ REC FROM DATA.FILE, CUST.ID ELSE
         RETURN
      END
      GOSUB ESCAPE.FIELD
      CLOSE DATA.FILE
ESCAPE.FIELD:*
      FIELD.VALUE = CHAR(34):CHAR(92)
      RETURN
      WRITE REC ON DATA.FILE, CUST.ID
      END
"""

        report = service_templates.validate_read_only_source(
            source,
            ["CUST.ID"],
            ["NAME"],
        )

        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any(
            check["check"] == "json_escaping" and check["severity"] == "passed"
            for check in report["checks"]
        ))
        self.assertTrue(any(
            check["check"] == "required_input_validation"
            and check["severity"] == "review"
            for check in report["checks"]
        ))

    # Catch inline mutations while ignoring operation names inside string values.
    def test_read_only_validator_catches_inline_updates_but_ignores_string_content(self):
        report = service_templates.validate_read_only_source(
            """      IF ALLOWED THEN WRITE REC ON DATA.FILE, RECORD.ID
      RESPONSE = '{"error":"WRITE is not an operation"}'
      EXECUTE SELECT.COMMAND RTNLIST SELECT.LIST
""",
            [],
            [],
        )

        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(report["prohibited_statements"]), 1)

    # Reject dynamic selection values that lack allowlist validation.
    def test_read_only_validator_blocks_unvalidated_dynamic_selection(self):
        report = service_templates.validate_read_only_source(
            """      SELECT.COMMAND = SELECT.COMMAND:' WITH NAME = "':QUERY.VALUE:'"'
      EXECUTE SELECT.COMMAND RTNLIST SELECT.LIST
""",
            [],
            [],
        )

        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any(
            check["check"] == "selection_input_safety" and check["severity"] == "error"
            for check in report["checks"]
        ))

    # Include contract mappings, performance cases, and release guidance in artifacts.
    def test_generated_package_contains_contract_mappings_and_release_guidance(self):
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
        report = {"performance_engine": {"stages": {"benchmarking": {"available": False}}}}
        artifacts = main._generated_service_artifacts(
            request,
            "MVIS.GEN.CUSTOMER.GET",
            "source",
            {
                "cust.id": {
                    "name": "CUST.ID",
                    "type": "D",
                    "attribute": 0,
                    "conversion_code": "",
                },
                "name": {
                    "name": "NAME",
                    "type": "D",
                    "attribute": 1,
                    "conversion_code": "",
                },
            },
            report,
        )

        self.assertIsNone(artifacts["template"])
        self.assertEqual(artifacts["base_template"], "MVIS.POC")
        self.assertEqual(artifacts["service_contract"]["input_mappings"][0]["dictionary_field"], "CUST.ID")
        self.assertEqual(artifacts["service_contract"]["output_mappings"][0]["json_property"], "name")
        self.assertNotIn("resource", artifacts["service_contract"])
        self.assertNotIn("resource", artifacts["example_request"])
        self.assertEqual(artifacts["performance_report"], report)
        self.assertTrue(artifacts["deployment_instructions"])
        self.assertTrue(artifacts["rollback_steps"])
        self.assertIn("compiler_validation", artifacts["static_validation"])
        self.assertTrue(any(
            case["category"] == "performance"
            for case in artifacts["test_cases"]
        ))

    # Check deterministic source passes hard safety checks without being compiled.
    def test_deterministic_read_only_reference_passes_hard_safety_checks(self):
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
        fields = {
            "cust.id": {"name": "CUST.ID", "type": "D", "attribute": 0},
            "name": {"name": "NAME", "type": "D", "attribute": 1},
        }

        source = main._generate_unibasic_source(request, "CUSTOMER", fields)["source"]
        report = main._validate_generated_source(request, source, fields)

        self.assertEqual(report["status"], "review_required")
        self.assertTrue(any(
            check["check"] == "selection_input_safety" and check["severity"] == "passed"
            for check in report["checks"]
        ))
        self.assertFalse(report["prohibited_statements"])


if __name__ == "__main__":
    unittest.main()
