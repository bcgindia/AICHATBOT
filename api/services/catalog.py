import logging

import uopy
from fastapi import HTTPException

from api.core.universe import read_dictionary_fields as _read_dictionary_fields
from api.core.universe import require_file as _require_file
from api.core.universe import universe_session
from api.models.common import CatalogValidationRequest

logger = logging.getLogger(__name__)

# Return the field metadata exposed in service validation results.
def _field_mapping(field: dict[str, str | int]) -> dict[str, str | int]:
    return {
        "name": field["name"],
        "type": field["type"],
        "attribute": field["attribute"],
    }

# Return dictionary fields so callers can build valid service requirements.
def get_catalog_fields(universe_file: str):
    try:
        with universe_session() as session:
            actual_name = _require_file(session, universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
        return {
            "available": True,
            "file": actual_name,
            "fields": [
                {
                    "name": field["name"],
                    "type": field["type"],
                    "attribute": field["attribute"],
                    "description": field["description"],
                    "conversion_code": field["conversion_code"],
                }
                for field in dictionary_fields.values()
                if field["type"] == "D"
            ],
        }
    except HTTPException:
        raise
    except uopy.UOError as exc:
        logger.exception("Unable to read dictionary metadata for %s", universe_file)
        raise HTTPException(
            status_code=503,
            detail="Dictionary metadata is unavailable for this UniVerse file.",
        ) from exc

# Verify requested service inputs and outputs against the live dictionary.
def validate_catalog_request(request: CatalogValidationRequest):
    from api.services.service_programs import _parse_equality_selection

    errors: list[str] = []
    input_mappings: list[dict[str, str | int | bool]] = []
    output_mappings: list[dict[str, str | int]] = []

    if not request.universe_file or not request.universe_file.strip():
        errors.append("Select a UniVerse file.")
    if request.http_method not in {"GET", "POST"}:
        errors.append("HTTP method must be GET or POST.")
    if not request.required_output_fields:
        errors.append("Specify at least one output field.")

    if errors and (not request.universe_file or request.http_method not in {"GET", "POST"}):
        return {
            "status": "invalid",
            "errors": errors,
            "input_mappings": input_mappings,
            "output_mappings": output_mappings,
        }

    try:
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file or "")
            dictionary_fields = _read_dictionary_fields(session, actual_name)

        selection = _parse_equality_selection(request.selection_logic or "")
        selection_conditions = selection[1] if selection else []
        used_selection_conditions = set()
        for parameter in request.input_parameters:
            field = dictionary_fields.get(parameter.name.strip().casefold())
            mapped_sample_value = parameter.sample_value
            if (
                field is None
                and parameter.name.strip() != "@ID"
                and len(request.input_parameters) == len(selection_conditions)
            ):
                condition_index = next(
                    (
                        index
                        for index, (_, value) in enumerate(selection_conditions)
                        if index not in used_selection_conditions
                        and value.casefold()
                        in {
                            parameter.name.strip().casefold(),
                            (parameter.sample_value or "").strip().casefold(),
                        }
                    ),
                    None,
                )
                if condition_index is None:
                    remaining_conditions = [
                        index
                        for index in range(len(selection_conditions))
                        if index not in used_selection_conditions
                    ]
                    condition_index = remaining_conditions[0] if remaining_conditions else None
                if condition_index is not None:
                    used_selection_conditions.add(condition_index)
                    field_name = selection_conditions[condition_index][0]
                    field = dictionary_fields.get(field_name.casefold())
                    if field is not None and not mapped_sample_value:
                        mapped_sample_value = parameter.name.strip()
            if field is None and parameter.name.strip() != "@ID":
                errors.append(f"Input field '{parameter.name}' was not found in the {actual_name} dictionary.")
            else:
                mapping = {
                    "name": str(field["name"]) if field else "@ID",
                    "required": parameter.required,
                    "universe_field": str(field["name"]) if field else "@ID",
                    "type": str(field["type"]) if field else "ID",
                }
                if mapped_sample_value:
                    mapping["sample_value"] = mapped_sample_value
                input_mappings.append(mapping)

        for name in request.required_output_fields:
            field = dictionary_fields.get(name.strip().casefold())
            if field is None:
                errors.append(f"Output field '{name}' was not found in the {actual_name} dictionary.")
            else:
                output_mappings.append(_field_mapping(field))

    except HTTPException:
        raise
    except uopy.UOError as exc:
        logger.exception("Unable to validate a UniVerse service specification")
        raise HTTPException(status_code=503, detail="UniVerse catalog validation is unavailable.") from exc

    return {
        "status": "invalid" if errors else "valid",
        "errors": errors,
        "input_mappings": input_mappings,
        "output_mappings": output_mappings,
    }
