# Routes for matching existing programs and generating service previews.
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from api.models.services import CandidateSourceCopyRequest, ServiceProgramGenerationRequest, ServiceProgramRequest
from api.services import service_programs as service_program_service

router = APIRouter()


# Find existing programs that may satisfy the requested service contract.
@router.post("/services/resolve")
def resolve_service_program(request: ServiceProgramRequest):
    return service_program_service.resolve_service_program(request)


# Generate a read-only service preview after validating the request.
@router.post("/services/generate")
def generate_service_program(request: ServiceProgramGenerationRequest):
    return service_program_service.generate_service_program(request)


# Create an in-memory preview adapted from a reviewed source candidate.
@router.post("/services/generate-from-candidate")
def generate_from_candidate(request: CandidateSourceCopyRequest):
    return service_program_service.generate_from_candidate(request)


@router.post("/services/generate-from-mvis-poc")
def generate_from_mvis_poc(request: CandidateSourceCopyRequest):
    return service_program_service.generate_from_candidate(request)


@router.get("/services/previews/{artifact_id}")
def get_generated_preview(artifact_id: str):
    return service_program_service.get_preview_artifact(artifact_id)


@router.get("/services/previews/{artifact_id}/download")
def download_generated_preview(artifact_id: str):
    artifact = service_program_service.get_preview_artifact(artifact_id)
    return PlainTextResponse(
        artifact["source"],
        media_type="text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="{artifact["filename"]}"',
        },
    )


@router.get("/services/generation-audit/{request_id}")
def get_generation_audit(request_id: str):
    return service_program_service.get_generation_audit(request_id)
