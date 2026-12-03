import logging

import uopy
from fastapi import HTTPException

from api.core.universe import read_dictionary_fields as _read_dictionary_fields
from api.core.universe import require_file as _require_file
from api.core.universe import universe_session
from api.models.records import RecordAskRequest, RecordLookupRequest
from api.services.service_programs import _interpret_record_id

logger = logging.getLogger(__name__)

# Read one UniVerse record and return the requested fields.
def lookup_record(request: RecordLookupRequest):
    try:
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
            actual_fields = []
            for requested_name in request.fields:
                field = dictionary_fields.get(requested_name.strip().casefold())
                if field is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Output field '{requested_name}' was not found in the {actual_name} dictionary.",
                    )
                actual_fields.append(str(field["name"]))

            with uopy.File(actual_name, session=session) as universe_file:
                result = universe_file.read_named_fields([request.record_id.strip()], actual_fields)
    except HTTPException:
        raise
    except uopy.UOFileError as exc:
        if getattr(exc, "code", None) == 30001:
            raise HTTPException(status_code=404, detail="No record matched that record ID.") from exc
        logger.exception("UniVerse record lookup failed for file %s", request.universe_file)
        raise HTTPException(status_code=502, detail="UniVerse record lookup failed.") from exc
    except uopy.UOError as exc:
        logger.exception("Unable to query the configured UniVerse account")
        raise HTTPException(status_code=503, detail="UniVerse record lookup is unavailable.") from exc

    record = result[3][0]
    return {
        "universe_file": actual_name,
        "record_id": request.record_id.strip(),
        "record": dict(zip(actual_fields, record)),
    }

# Validate record lookup fields and extract the record ID from natural language.
def interpret_record_request(request: RecordAskRequest):
    try:
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
            for requested_name in request.fields:
                if requested_name.strip().casefold() not in dictionary_fields:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Output field '{requested_name}' was not found in the {actual_name} dictionary.",
                    )
    except HTTPException:
        raise
    except uopy.UOError as exc:
        logger.exception("Unable to verify fields for an AI-assisted record request")
        raise HTTPException(status_code=503, detail="UniVerse catalog validation is unavailable.") from exc

    record_id = _interpret_record_id(request.request)
    return {"universe_file": actual_name, "record_id": record_id}
