# Routes for source analysis, repository search, and inventory operations.
from fastapi import APIRouter, Query

from api.models.intelligence import IntelligenceRequest, InventorySearchRequest, RepositorySearchRequest
from api.services import intelligence as intelligence_service

router = APIRouter()


# Combine source candidates, dictionary fields, and static performance findings.
@router.post("/intelligence/analyze")
def analyze_service_intelligence(request: IntelligenceRequest):
    return intelligence_service.analyze_service_intelligence(request)


# Search source text in the account's UniBasic program libraries.
@router.post("/intelligence/search")
def search_repository(request: RepositorySearchRequest):
    return intelligence_service.search_repository(request)


# Rebuild and persist the source inventory and SQLite catalog.
@router.post("/intelligence/inventory/ingest")
def ingest_code_inventory():
    return intelligence_service.ingest_code_inventory()


# Return a paginated inventory and optionally include its dependency graph.
@router.get("/intelligence/inventory")
def get_code_inventory(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    include_graph: bool = False,
):
    return intelligence_service.get_code_inventory(offset, limit, include_graph)


# Search inventory data using the requested exact, semantic, or hybrid mode.
@router.post("/intelligence/inventory/search")
def search_code_inventory(request: InventorySearchRequest):
    return intelligence_service.search_code_inventory(request)
