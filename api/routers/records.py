# Routes for direct record lookup and record-ID interpretation.
from fastapi import APIRouter

from api.models.records import RecordAskRequest, RecordLookupRequest
from api.services import records as records_service

router = APIRouter()


# Read the requested dictionary fields from one identified record.
@router.post("/records/lookup")
def lookup_record(request: RecordLookupRequest):
    return records_service.lookup_record(request)


# Validate requested fields and extract an explicit record ID from the prompt.
@router.post("/records/interpret")
def interpret_record_request(request: RecordAskRequest):
    return records_service.interpret_record_request(request)
