# Routes for source analysis, repository search, and inventory operations.
from fastapi import APIRouter, Query

from api.models.intelligence import (
    IntelligenceRequest,
    InventorySearchRequest,
    RepositorySearchRequest,
)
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
def ingest_code_inventory(
    incremental: bool = True,
    batch_size: int = Query(default=100, ge=1, le=1000),
):
    return intelligence_service.ingest_code_inventory(incremental=incremental, batch_size=batch_size)


@router.get("/intelligence/inventory/index-status")
def get_inventory_index_status():
    return intelligence_service.get_inventory_index_status()


@router.get("/intelligence/inventory/index-status/{run_id}")
def get_inventory_index_run_status(run_id: str):
    return intelligence_service.get_inventory_index_run_status(run_id)


@router.get("/intelligence/dependencies/status")
def get_dependency_analysis_status():
    return intelligence_service.get_dependency_analysis_status()


@router.get("/intelligence/dependencies")
def get_program_dependency_graph(
    program: str = Query(min_length=1, max_length=512),
    direction: str = Query(default="dependencies", pattern="^(dependencies|dependents)$"),
    depth: int = Query(default=1, ge=1, le=10),
    limit: int = Query(default=250, ge=1, le=1000),
):
    return intelligence_service.get_program_dependency_graph(
        program,
        direction=direction,
        depth=depth,
        limit=limit,
    )


@router.get("/intelligence/dependencies/trace")
def trace_dependency_workflow(
    source: str = Query(min_length=1, max_length=512),
    target: str = Query(min_length=1, max_length=512),
    max_depth: int = Query(default=10, ge=1, le=20),
    limit: int = Query(default=50, ge=1, le=100),
):
    return intelligence_service.trace_dependency_workflow(
        source,
        target,
        max_depth=max_depth,
        limit=limit,
    )


@router.get("/intelligence/dependencies/cycles")
def get_dependency_cycles(limit: int = Query(default=100, ge=1, le=500)):
    return intelligence_service.get_dependency_cycles(limit=limit)


@router.post("/intelligence/inventory/index-cancel/{run_id}")
def cancel_inventory_index_run(run_id: str):
    return intelligence_service.cancel_inventory_index_run(run_id)


@router.post("/intelligence/inventory/index-resume/{run_id}")
def resume_inventory_index_run(run_id: str, batch_size: int = Query(default=100, ge=1, le=1000)):
    return intelligence_service.resume_inventory_index_run(run_id, batch_size)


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
