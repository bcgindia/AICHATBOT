# Regression coverage for the public API routes and request-model shapes.
import unittest

import main


class ApiRouteRegressionTests(unittest.TestCase):
    # Keep route paths, methods, and request models compatible with existing clients.
    def test_existing_paths_methods_and_request_models_are_registered(self):
        openapi = main.app.openapi()
        routes = {
            (method.upper(), path): operation
            for path, operations in openapi["paths"].items()
            for method, operation in operations.items()
            if method in {"get", "post"}
        }

        expected_request_models = {
            ("GET", "/health"): None,
            ("GET", "/catalog/{universe_file}/fields"): None,
            ("POST", "/catalog/validate"): "CatalogValidationRequest",
            ("POST", "/intelligence/analyze"): "IntelligenceRequest",
            ("POST", "/intelligence/search"): "RepositorySearchRequest",
            ("POST", "/intelligence/inventory/ingest"): None,
            ("GET", "/intelligence/inventory"): None,
            ("GET", "/intelligence/inventory/index-status"): None,
            ("GET", "/intelligence/inventory/index-status/{run_id}"): None,
            ("GET", "/intelligence/dependencies/status"): None,
            ("GET", "/intelligence/dependencies"): None,
            ("GET", "/intelligence/dependencies/trace"): None,
            ("GET", "/intelligence/dependencies/cycles"): None,
            ("POST", "/intelligence/inventory/index-cancel/{run_id}"): None,
            ("POST", "/intelligence/inventory/index-resume/{run_id}"): None,
            ("POST", "/intelligence/inventory/search"): "InventorySearchRequest",
            ("POST", "/services/resolve"): "ServiceProgramRequest",
            ("POST", "/services/generate"): "ServiceProgramGenerationRequest",
            ("POST", "/services/generate-from-candidate"): "CandidateSourceCopyRequest",
            ("POST", "/services/generate-from-mvis001"): "Mvis001SourceGenerationRequest",
            ("GET", "/services/previews/{artifact_id}"): None,
            ("GET", "/services/previews/{artifact_id}/download"): None,
            ("GET", "/services/generation-audit/{request_id}"): None,
            ("POST", "/records/lookup"): "RecordLookupRequest",
            ("POST", "/records/interpret"): "RecordAskRequest",
        }

        self.assertEqual(set(routes), set(expected_request_models))
        for route, expected_model in expected_request_models.items():
            operation = routes[route]
            body_schema = (
                operation.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            if expected_model is None:
                self.assertIsNone(body_schema, route)
            else:
                self.assertEqual(
                    body_schema,
                    {"$ref": f"#/components/schemas/{expected_model}"},
                    route,
                )

    # Prevent accidental changes to the documented request schema properties.
    def test_existing_request_model_field_shapes_are_retained(self):
        schemas = main.app.openapi()["components"]["schemas"]
        expected_properties = {
            "InputParameter": {"name", "required", "sample_value"},
            "CatalogValidationRequest": {
                "universe_file", "http_method", "input_parameters",
                "selection_logic", "required_output_fields", "response_format",
                "expected_record_volume", "data_access_intent",
            },
            "ServiceProgramRequest": {
                "universe_file", "http_method", "input_parameters",
                "selection_logic", "required_output_fields", "data_access_intent",
                "response_format", "expected_record_volume",
                "rejected_candidate_ids", "rejected_candidates",
            },
            "ServiceProgramGenerationRequest": {
                "universe_file", "http_method", "input_parameters",
                "selection_logic", "required_output_fields", "response_format",
                "expected_record_volume", "data_access_intent", "allow_new_implementation",
                "rejected_candidate_ids", "rejected_candidates",
            },
            "CandidateSourceCopyRequest": {
                "universe_file", "http_method", "input_parameters",
                "selection_logic", "required_output_fields", "response_format",
                "expected_record_volume", "data_access_intent", "allow_new_implementation",
                "selected_program", "rejected_candidate_ids", "rejected_candidates",
                "selected_candidate_identity",
            },
            "RecordLookupRequest": {"universe_file", "record_id", "fields"},
            "RecordAskRequest": {"universe_file", "request", "fields"},
            "IntelligenceRequest": {
                "universe_file", "http_method", "input_parameters",
                "selection_logic", "required_output_fields", "response_format",
                "expected_record_volume", "data_access_intent",
            },
            "RepositorySearchRequest": {"query", "limit"},
            "InventorySearchRequest": {"query", "mode", "limit"},
        }

        for model, properties in expected_properties.items():
            self.assertEqual(set(schemas[model]["properties"]), properties, model)
