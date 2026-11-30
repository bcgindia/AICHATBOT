# Routes for catalog field discovery and service-request validation.
from fastapi import APIRouter

from api.models.common import CatalogValidationRequest
from api.services import catalog as catalog_service

router = APIRouter()


# Return physical dictionary fields available for a UniVerse file.
@router.get("/catalog/{universe_file}/fields")
def get_catalog_fields(universe_file: str):
    return catalog_service.get_catalog_fields(universe_file)


# Validate requested inputs and outputs against the live file dictionary.
@router.post("/catalog/validate")
def validate_catalog_request(request: CatalogValidationRequest):
    return catalog_service.validate_catalog_request(request)
