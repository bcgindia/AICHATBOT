# Request schemas for finding, generating, and adapting UniBasic service programs.
from pydantic import BaseModel, Field

from api.models.common import CatalogValidationRequest, InputParameter


class ServiceProgramRequest(BaseModel):
    universe_file: str = Field(min_length=1, max_length=128)
    http_method: str = Field(min_length=3, max_length=4)
    input_parameters: list[str] = Field(default_factory=list, max_length=30)
    selection_logic: str | None = None
    required_output_fields: list[str] = Field(default_factory=list, max_length=30)
    data_access_intent: str | None = None


class ServiceProgramGenerationRequest(CatalogValidationRequest):
    universe_file: str = Field(min_length=1, max_length=128)
    http_method: str = Field(min_length=3, max_length=4)
    input_parameters: list[InputParameter] = Field(default_factory=list, max_length=30)
    selection_logic: str = Field(min_length=1, max_length=2000)
    required_output_fields: list[str] = Field(min_length=1, max_length=30)
    response_format: str = Field(min_length=1, max_length=40)
    expected_record_volume: str = Field(min_length=1, max_length=80)
    data_access_intent: str = Field(min_length=1, max_length=40)
    allow_new_implementation: bool = False


class CandidateSourceCopyRequest(ServiceProgramGenerationRequest):
    selected_program: str = Field(min_length=1, max_length=512)
