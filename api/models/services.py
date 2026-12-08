# Request schemas for finding, generating, and adapting UniBasic service programs.
from pydantic import BaseModel, ConfigDict, Field

from api.models.common import CatalogValidationRequest, InputParameter


class ServiceProgramRequest(BaseModel):
    universe_file: str = Field(min_length=1, max_length=128)
    http_method: str = Field(min_length=3, max_length=4)
    input_parameters: list[str] = Field(default_factory=list, max_length=30)
    selection_logic: str | None = None
    required_output_fields: list[str] = Field(default_factory=list, max_length=30)
    response_format: str | None = None
    expected_record_volume: str | None = None
    data_access_intent: str | None = None
    rejected_candidate_ids: list[str] = Field(default_factory=list, max_length=100)
    rejected_candidates: list[str] = Field(default_factory=list, max_length=100)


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
    rejected_candidate_ids: list[str] = Field(default_factory=list, max_length=100)
    rejected_candidates: list[str] = Field(default_factory=list, max_length=100)


class CandidateSourceCopyRequest(ServiceProgramGenerationRequest):
    selected_program: str = Field(min_length=1, max_length=512)
    selected_candidate_identity: str | None = Field(default=None, max_length=128)


class Mvis001SourceGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_file: str = Field(min_length=1, max_length=128)
    input_parameters: list[str] = Field(default_factory=list, max_length=30)
    required_output_fields: list[str] = Field(default_factory=list, max_length=30)
