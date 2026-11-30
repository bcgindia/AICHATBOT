# Tests service-intelligence request mapping and report construction.
from contextlib import contextmanager
import unittest
from unittest.mock import patch

from api.models.intelligence import IntelligenceRequest
from api.services import intelligence


class IntelligenceEndpointTests(unittest.TestCase):
    # Verify the endpoint correlates the request with source and dictionary results.
    def test_analysis_correlates_request_with_service_resolution_and_catalog(self):
        request = IntelligenceRequest(
            universe_file="CUSTOMER",
            http_method="GET",
            input_parameters=[{"name": "CUST.ID", "required": True}],
            selection_logic="SELECT CUSTOMER WITH CUST.ID = CUST.ID",
            required_output_fields=["NAME"],
            response_format="Single JSON object",
            expected_record_volume="Small",
            data_access_intent="Read-only",
        )
        resolution = {"status": "reuse", "programs": []}
        dictionary_fields = {"name": {"name": "NAME", "type": "D", "attribute": 1}}
        report = {"code_intelligence": {}, "data_intelligence": {}, "performance_engine": {}}

        # Supply a context-managed stand-in for the UniVerse session.
        @contextmanager
        def fake_session():
            yield object()

        with (
            patch.object(intelligence, "_resolve_existing_service_program", return_value=resolution) as resolve,
            patch.object(intelligence, "universe_session", fake_session),
            patch.object(intelligence, "_require_file", return_value="CUSTOMER") as require_file,
            patch.object(intelligence, "_read_dictionary_fields", return_value=dictionary_fields),
            patch.object(intelligence, "_service_intelligence_report", return_value=report) as build_report,
        ):
            result = intelligence.analyze_service_intelligence(request)

        resolve.assert_called_once()
        resolved_request = resolve.call_args.args[0]
        self.assertEqual(resolved_request.universe_file, "CUSTOMER")
        self.assertEqual(resolved_request.input_parameters, ["CUST.ID"])
        require_file.assert_called_once()
        build_report.assert_called_once_with(request, dictionary_fields, resolution)
        self.assertIs(result, report)
