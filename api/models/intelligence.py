# Request schemas for service analysis and repository or inventory searches.
from pydantic import BaseModel, Field

from api.models.common import CatalogValidationRequest


class IntelligenceRequest(CatalogValidationRequest):
    universe_file: str = Field(min_length=1, max_length=128)
    http_method: str = Field(min_length=3, max_length=4)


class RepositorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=25, ge=1, le=100)


class InventorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    mode: str = Field(default="hybrid", pattern="^(exact|semantic|hybrid)$")
    limit: int = Field(default=25, ge=1, le=100)


