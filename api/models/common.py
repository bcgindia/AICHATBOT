# Shared request schemas used by catalog and service-generation endpoints.
from pydantic import BaseModel, Field


class InputParameter(BaseModel):
    name: str
    required: bool = True
    sample_value: str | None = None


class CatalogValidationRequest(BaseModel):
    universe_file: str | None = None
    http_method: str | None = None
    input_parameters: list[InputParameter] = Field(default_factory=list)
    selection_logic: str | None = None
    required_output_fields: list[str] = Field(default_factory=list)
    response_format: str | None = None
    expected_record_volume: str | None = None
    data_access_intent: str | None = None
