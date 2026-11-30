# Exposes the FastAPI application and legacy service aliases used by existing scripts.
import logging
import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

load_dotenv(Path(__file__).with_name(".env"))

from api.core import config
from api.core.universe import read_dictionary_fields as _read_dictionary_fields
from api.core.universe import require_file as _require_file
from api.core.universe import universe_session
from api.models.common import CatalogValidationRequest, InputParameter
from api.models.intelligence import IntelligenceRequest, InventorySearchRequest, RepositorySearchRequest
from api.models.records import RecordAskRequest, RecordLookupRequest
from api.models.services import CandidateSourceCopyRequest, ServiceProgramGenerationRequest, ServiceProgramRequest
from api.routers import catalog, health, intelligence, records, services
from api.services.catalog import _field_mapping, validate_catalog_request
from api.services.intelligence import _enrich_inventory_dictionaries, analyze_service_intelligence as _analyze_service_intelligence_service, get_code_inventory as _get_code_inventory_service, ingest_code_inventory as _ingest_code_inventory_service, search_code_inventory as _search_code_inventory_service, search_repository as _search_repository_service
from api.services.service_programs import (
    _copy_candidate_with_outputs,
    _generate_unibasic_source,
    _generate_unibasic_source_with_openai,
    _generated_service_artifacts,
    _interpret_record_id,
    _json_field_name,
    _normalize_program_name,
    _parse_equality_selection,
    _parse_program_selection,
    _program_source_metadata,
    _resolve_existing_service_program,
    _search_repository_sources,
    _selection_for_generation,
    _selection_signature,
    _service_intelligence_report,
    _validate_generated_source,
    _replace_unibasic_identifiers,
)
from api.services.records import interpret_record_request as _interpret_record_request_service, lookup_record as _lookup_record_service
from api.services.health import health as _health_service
import inventory as code_inventory
import search_index
import service_templates

logger = logging.getLogger(__name__)
PROJECT_ROOT = config.PROJECT_ROOT
UNIVERSE_ACCOUNT = config.UNIVERSE_ACCOUNT
AI_CHATBOT_DIR = config.AI_CHATBOT_DIR
ACCOUNT_ROOT = config.ACCOUNT_ROOT
INVENTORY_PATH = config.INVENTORY_PATH
CATALOG_PATH = config.CATALOG_PATH

app = FastAPI(debug=False)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
for api_router in (health.router, catalog.router, intelligence.router, services.router, records.router):
    app.include_router(api_router)

# Preserve imports used by existing scripts and tests while routing requests through APIRouter modules.
health = _health_service
get_catalog_fields = catalog.get_catalog_fields
analyze_service_intelligence = intelligence.analyze_service_intelligence
search_repository = intelligence.search_repository
ingest_code_inventory = intelligence.ingest_code_inventory
get_code_inventory = intelligence.get_code_inventory
search_code_inventory = intelligence.search_code_inventory
resolve_service_program = services.resolve_service_program
generate_service_program = services.generate_service_program
generate_from_candidate = services.generate_from_candidate
lookup_record = records.lookup_record
interpret_record_request = records.interpret_record_request

if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.getenv("AI_CHATBOT_HOST", "127.0.0.1"),
        port=int(os.getenv("AI_CHATBOT_PORT", "8000")),
    )
