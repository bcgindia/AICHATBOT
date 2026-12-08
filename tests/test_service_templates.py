# Confirms governance templates reject unsafe writes and pick the correct read-only template.
import unittest
from unittest.mock import patch

from pydantic import ValidationError

import main
import service_templates


class ServiceTemplateTests(unittest.TestCase):
    # Button 1 uses a fixed MVIS001 source rather than a selectable template.
    def test_old_template_catalog_is_removed(self):
        self.assertFalse(hasattr(service_templates, "SERVICE_TEMPLATES"))
        self.assertFalse(hasattr(service_templates, "choose_template"))
        self.assertFalse(hasattr(service_templates, "get_template"))

    def test_mvis001_adapter_changes_only_dynamic_sections_and_handles_field_counts(self):
        from api.services import service_programs

        template = (
            "* unchanged header\r\n"
            "      OUTPUT.FIELD.NAMES = ''\r\n"
            "      OUTPUT.FIELD.NAMES<1> = 'OLD.ONE'\r\n"
            "      OUTPUT.FIELD.NAMES<2> = 'OLD.TWO'\r\n"
            "      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)\r\n"
            "      INPUT.FIELD.NAMES = ''\r\n"
            "      INPUT.FIELD.NAMES<1> = 'OLD.INPUT'\r\n"
            "      INPUT.FIELD.CNT = DCOUNT(INPUT.FIELD.NAMES, @AM)\r\n"
            "      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)\r\n"
            "      FILENAME = 'CUSTOMER'\r\n"
            "      OPEN '', FILENAME TO TEMPFILE ELSE NOT.OPENED<-1> = FILENAME\r\n"
            "      OPEN 'DICT', FILENAME TO DICT.FILE ELSE NOT.OPENED<-1> = 'DICT ':FILENAME\r\n"
            "      KEEP.THIS.LOGIC = 1\r\n"
        )

        first = service_programs._adapt_mvis001_source(
            template,
            "ORDERS",
            ["ORDER_ID"],
            ["PHONE", "COUNTRY"],
        )
        expected_first = (
            "* unchanged header\r\n"
            "      OUTPUT.FIELD.NAMES = ''\r\n"
            "      OUTPUT.FIELD.NAMES<1> = 'PHONE'\r\n"
            "      OUTPUT.FIELD.NAMES<2> = 'COUNTRY'\r\n"
            "      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)\r\n"
            "      INPUT.FIELD.NAMES = ''\r\n"
            "      INPUT.FIELD.NAMES<1> = 'ORDER_ID'\r\n"
            "      INPUT.FIELD.CNT = DCOUNT(INPUT.FIELD.NAMES, @AM)\r\n"
            "      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)\r\n"
            "      FILENAME = 'ORDERS'\r\n"
            "      OPEN '', FILENAME TO TEMPFILE ELSE NOT.OPENED<-1> = FILENAME\r\n"
            "      OPEN 'DICT', FILENAME TO DICT.FILE ELSE NOT.OPENED<-1> = 'DICT ':FILENAME\r\n"
            "      KEEP.THIS.LOGIC = 1\r\n"
        )
        self.assertEqual(first, expected_first)

        fewer_outputs = service_programs._adapt_mvis001_source(
            template,
            "INVOICES",
            ["INVOICE_ID", "DATE"],
            ["TOTAL"],
        )
        self.assertIn("OUTPUT.FIELD.NAMES<1> = 'TOTAL'\r\n", fewer_outputs)
        self.assertNotIn("OUTPUT.FIELD.NAMES<2>", fewer_outputs)
        self.assertIn("INPUT.FIELD.NAMES<2> = 'DATE'\r\n", fewer_outputs)
        self.assertIn("FILENAME = 'INVOICES'\r\n", fewer_outputs)
        empty_fields = service_programs._adapt_mvis001_source(
            template,
            "CUSTOMER",
            [],
            [],
        )
        self.assertIn("OUTPUT.FIELD.NAMES = ''\r\n", empty_fields)
        self.assertNotIn("OUTPUT.FIELD.NAMES<1>", empty_fields)
        self.assertNotIn("INPUT.FIELD.NAMES<1>", empty_fields)

    def test_button_1_uses_only_mvis001_and_parameter_names_not_samples(self):
        from api.models.services import Mvis001SourceGenerationRequest
        from api.services import service_programs

        template = (
            "      OUTPUT.FIELD.NAMES = ''\n"
            "      OUTPUT.FIELD.NAMES<1> = 'OLD'\n"
            "      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)\n"
            "      INPUT.FIELD.NAMES = ''\n"
            "      INPUT.FIELD.NAMES<1> = 'OLD.INPUT'\n"
            "      INPUT.FIELD.CNT = DCOUNT(INPUT.FIELD.NAMES, @AM)\n"
            "      FILENAME = 'CUSTOMER'\n"
            "      OPEN '', FILENAME TO TEMPFILE ELSE NOT.OPENED<-1> = FILENAME\n"
            "      OPEN 'DICT', FILENAME TO DICT.FILE ELSE NOT.OPENED<-1> = 'DICT ':FILENAME\n"
        )
        request = Mvis001SourceGenerationRequest(
            universe_file="ORDERS",
            input_parameters=["ORDER_ID"],
            required_output_fields=["PHONE"],
        )
        with self.assertRaises(ValidationError):
            Mvis001SourceGenerationRequest.model_validate({
                **request.model_dump(),
                "selected_program": "MVIS.POC",
            })

        with (
            patch.object(
                service_programs,
                "_read_embedded_mvis001_source",
                return_value=(template, "template-hash"),
            ),
            patch.object(
                service_programs,
                "persist_preview_artifact",
                return_value={"artifact_id": "preview-1", "filename": "MVIS.POC.preview"},
            ),
            patch.object(
                service_programs,
                "_read_mvis_poc_source",
                side_effect=AssertionError("Button 1 must not load MVIS.POC"),
            ),
        ):
            result = service_programs.generate_from_mvis001(request)

        self.assertEqual(result["generation_provider"], "mvis001-local")
        self.assertIn("INPUT.FIELD.NAMES<1> = 'ORDER_ID'", result["source"])
        self.assertNotIn("SAMPLE-VALUE", result["source"])
        self.assertIn("OUTPUT.FIELD.NAMES<1> = 'PHONE'", result["source"])
        self.assertIn("FILENAME = 'ORDERS'", result["source"])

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
