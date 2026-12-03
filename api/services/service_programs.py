import json
import logging
import os
import re
import hashlib
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

import uopy
from fastapi import HTTPException

import inventory as code_inventory
import service_templates
import search_index
from unibasic import parse_source
from unibasic.dependencies import analyze_source
from api.core.config import ACCOUNT_ROOT, UNIVERSE_ACCOUNT, source_roots
from api.core.universe import read_dictionary_fields as _read_dictionary_fields
from api.core.universe import require_file as _require_file
from api.core.universe import universe_session
from api.models.common import InputParameter
from api.models.intelligence import IntelligenceRequest
from api.models.services import CandidateSourceCopyRequest, ServiceProgramGenerationRequest, ServiceProgramRequest
from api.services.catalog import validate_catalog_request

logger = logging.getLogger(__name__)


def _preview_directory() -> Path:
    return (Path(__file__).resolve().parents[2] / ".aichatbot" / "previews").resolve()


def _preview_filename(program_name: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", program_name.strip())
    safe_name = safe_name.strip("._") or "unibasic-program"
    return f"{safe_name}.preview"


def persist_preview_artifact(
    source: str,
    program_name: str,
    provenance: dict[str, object],
) -> dict[str, object]:
    preview_directory = _preview_directory()
    preview_directory.mkdir(parents=True, exist_ok=True)
    artifact_id = uuid.uuid4().hex
    filename = _preview_filename(program_name)
    preview_path = preview_directory / f"{artifact_id}.preview"
    preview_path.write_text(source, encoding="utf-8", newline="\n")
    metadata_path = preview_directory / f"{artifact_id}.json"
    metadata = {
        "artifact_id": artifact_id,
        "filename": filename,
        "content_hash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "source": source,
        "provenance": provenance,
    }
    metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "artifact_id": artifact_id,
        "filename": filename,
        "content_hash": metadata["content_hash"],
        "provenance": provenance,
    }


def get_preview_artifact(artifact_id: str) -> dict[str, object]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", artifact_id):
        raise HTTPException(status_code=422, detail="Invalid preview artifact identity.")
    preview_directory = _preview_directory()
    metadata_path = preview_directory / f"{artifact_id}.json"
    preview_path = preview_directory / f"{artifact_id}.preview"
    if not metadata_path.is_file() or not preview_path.is_file():
        raise HTTPException(status_code=404, detail="Preview artifact was not found.")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        source = preview_path.read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=503, detail="Preview artifact is unreadable.") from exc
    metadata["source"] = source
    return metadata


def record_generation_audit(**kwargs: object) -> dict[str, object]:
    return search_index.record_phase4_generation_audit(
        str(kwargs["request_id"]),
        workflow=str(kwargs["workflow"]),
        status=str(kwargs["status"]),
        questionnaire=dict(kwargs["questionnaire"]),
        candidate_list=list(kwargs["candidate_list"]),
        rejected_candidates=list(kwargs["rejected_candidates"]),
        generation_specification=dict(kwargs["generation_specification"]),
        openai_status=str(kwargs["openai_status"]),
        reuse_check=dict(kwargs.get("reuse_check") or {}),
        preview_artifact_id=(
            str(kwargs["preview_artifact_id"])
            if kwargs.get("preview_artifact_id")
            else None
        ),
        generated_source_hash=(
            str(kwargs["generated_source_hash"])
            if kwargs.get("generated_source_hash")
            else None
        ),
        parser_status=(
            str(kwargs["parser_status"])
            if kwargs.get("parser_status")
            else None
        ),
        error_detail=str(kwargs.get("error_detail") or ""),
        path=kwargs.get("path"),
    )


def get_generation_audit(request_id: str) -> dict[str, object]:
    try:
        return search_index.get_phase4_generation_audit(
            request_id,
            path=search_index.CATALOG_PATH,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Generation audit record was not found.") from exc


def verify_readonly_u2_context(
    logical_files: list[str],
    record_ids: dict[str, list[str]] | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "connected": False,
        "account_configured": bool(
            os.environ.get("UNIVERSE_HOST")
            and os.environ.get("UNIVERSE_USER")
            and os.environ.get("UNIVERSE_PASSWORD")
            and os.environ.get("UNIVERSE_ACCOUNT")
        ),
        "files": {},
        "mutation_operations_attempted": [],
    }
    if not result["account_configured"]:
        result["limitation"] = "Live U2 credentials were not configured."
        return result
    try:
        with universe_session() as session:
            result["connected"] = True
            for logical_file in logical_files:
                file_result: dict[str, object] = {
                    "logical_file": logical_file,
                    "opened": False,
                    "record_ids": [],
                    "record_read_count": 0,
                    "status": "unresolved",
                }
                try:
                    with uopy.File(logical_file, session=session) as opened_file:
                        file_result["opened"] = True
                        ids = uopy.List(session=session).select(opened_file).read_list().list
                        requested_ids = (record_ids or {}).get(logical_file, [])
                        candidates = (
                            [str(item) for item in requested_ids]
                            if requested_ids
                            else [str(item) for item in ids[:20]]
                        )
                        for record_id in candidates:
                            try:
                                opened_file.read(record_id)
                                file_result["record_read_count"] += 1
                            except uopy.UOError:
                                continue
                        file_result["record_ids"] = candidates
                        file_result["status"] = (
                            "records_read"
                            if file_result["record_read_count"]
                            else "file_opened_no_records_read"
                        )
                except uopy.UOError:
                    file_result["status"] = "logical_file_unresolved"
                result["files"][logical_file] = file_result
    except (HTTPException, uopy.UOError, OSError, KeyError) as exc:
        result["connected"] = False
        result["limitation"] = f"Live U2 verification unavailable: {exc.__class__.__name__}"
    return result


def read_limited_mvis_mapping_context(
    universe_file: str,
    input_parameters: list[str],
    required_output_fields: list[str],
    candidate_source: str = "",
    candidate_dependencies: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    context: dict[str, object] = {
        "status": "unavailable",
        "mapping_identity": None,
        "request": [],
        "response": [],
        "limitations": [
            "No relevant mapping evidence was verified.",
        ],
    }
    sources = [candidate_source]
    for dependency in candidate_dependencies or []:
        if isinstance(dependency, dict) and isinstance(dependency.get("source"), str):
            sources.append(str(dependency["source"]))

    analysis = analyze_source("\n".join(sources), inventory_name=universe_file)
    logical_files: set[str] = set()
    for fact in analysis.get("facts", {}).get("files", []):
        value = str(fact.get("value") or "").strip().strip('"\'')
        if value:
            logical_files.add(value)
    for fact in analysis.get("facts", {}).get("calls", []):
        details = fact.get("details", {})
        for argument in details.get("arguments", []):
            if re.fullmatch(r"[A-Z][A-Z0-9_.-]*", str(argument)):
                logical_files.add(str(argument))

    wanted_terms = {
        term
        for term in [
            universe_file,
            *input_parameters,
            *required_output_fields,
        ]
        if str(term).strip()
    }
    request_mapping: list[dict[str, object]] = []
    response_mapping: list[dict[str, object]] = []
    try:
        with universe_session() as session:
            for logical_file in sorted(logical_files, key=str.casefold):
                try:
                    with uopy.File(logical_file, session=session) as mapping_file:
                        record_ids = uopy.List(session=session).select(mapping_file).read_list().list
                        for record_id in record_ids:
                            record_id_text = str(record_id).strip()
                            if not record_id_text:
                                continue
                            try:
                                record = mapping_file.read(record_id_text).list
                            except uopy.UOError:
                                continue
                            record_text = "\n".join(str(line) for line in record)
                            terms = {
                                term
                                for term in wanted_terms
                                if re.search(rf"\b{re.escape(term)}\b", record_text, re.IGNORECASE)
                            }
                            if not terms:
                                continue
                            mapping = {
                                "logical_file": logical_file,
                                "mapping_identity": record_id_text,
                                "status": "found_and_matched",
                                "record_terms": sorted(terms, key=str.casefold),
                                "record_structure": {
                                    "line_count": len(record_text.splitlines()),
                                    "xml_like": bool(re.search(r"<[^>]+>", record_text)),
                                    "structure_kind": "xml" if re.search(r"<[^>]+>", record_text) else "unstructured",
                                },
                                "evidence_states": {
                                    "logical_file_opened": True,
                                    "record_read": True,
                                    "record_interpreted": bool(re.search(r"<[^>]+>|[=:]", record_text)),
                                    "business_use_verified": False,
                                },
                                "source": record_text[:4000],
                            }
                            request_mapping.append(mapping)
                            response_mapping.append(mapping)
                except uopy.UOError:
                    continue
    except (HTTPException, uopy.UOError, OSError, KeyError) as exc:
        context["limitations"].append(
            f"Mapping records are unavailable: {getattr(exc, 'detail', str(exc))}"
        )
        return context

    if request_mapping or response_mapping:
        context.update({
            "status": "found_partial",
            "mapping_identity": [
                item["mapping_identity"]
                for item in [*request_mapping, *response_mapping]
            ],
            "request": request_mapping,
            "response": response_mapping,
            "limitations": [
                "Mappings are limited read-only evidence; complete runtime verification remains unresolved.",
            ],
        })
    return context

# Normalize names for comparisons that ignore punctuation and case.
def _normalize_program_name(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())

# Extract source-declared interface, database logic, and dependencies.
def _program_source_metadata(
    source: str,
    file_name: str,
) -> dict[str, object]:
    header = re.search(
        r"^\s*(?:SUBROUTINE|PROGRAM)\s+([A-Z0-9_. -]+)(?:\s*\(([^)]*)\))?\s*$",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    program_name = header.group(1).strip() if header else Path(file_name).stem

    formal_parameters = [
        item.strip()
        for item in ((header.group(2) if header else None) or "").split(",")
        if item.strip()
    ]
    output_parameters = {"RESPONSE", "RESPONSEDATA", "HTTPSTATUS", "ERRORMESSAGE", "REQUESTURL"}
    input_parameters = [
        item
        for item in formal_parameters
        if _normalize_program_name(item) not in output_parameters
    ]
    active_source = "\n".join(
        line for line in source.splitlines()
        if not line.lstrip().startswith(("*", "!"))
    )
    open_handles = {
        handle.upper(): _normalize_program_name(opened_file)
        for opened_file, handle in re.findall(
            r"\bOPEN(?:\s+DICT)?\s+[\"']?([A-Z0-9_.-]+)[\"']?\s+TO\s+([A-Z][A-Z0-9_.-]*)",
            active_source,
            flags=re.IGNORECASE,
        )
    }
    opened_files = set(open_handles.values())
    record_files: dict[str, set[str]] = {}
    for record_variable, handle in re.findall(
        r"\bREADU?\s+([A-Z][A-Z0-9_.-]*)\s+FROM\s+([A-Z][A-Z0-9_.-]*)\s*,",
        active_source,
        flags=re.IGNORECASE,
    ):
        file_name = open_handles.get(handle.upper())
        if file_name:
            record_files.setdefault(record_variable.upper(), set()).add(file_name)

    declared_output_fields = {
        _normalize_program_name(name)
        for name in re.findall(
            r"\bFIELD\.NAMES\s*<\s*\d+\s*>\s*=\s*[\"']([^\"']+)[\"']",
            source,
            flags=re.IGNORECASE,
        )
    }
    output_mappings: dict[str, dict[str, object]] = {}
    output_assignment_pattern = re.compile(
        r"^\s*([A-Z][A-Z0-9_.-]*)\s*=\s*([A-Z][A-Z0-9_.-]*)\s*<\s*(\d+)"
        r"(?:\s*,\s*(\d+))?\s*>",
        flags=re.IGNORECASE | re.MULTILINE,
    )
    for match in output_assignment_pattern.finditer(source):
        output_name, record_variable, attribute, value_position = match.groups()
        bound_files = record_files.get(record_variable.upper(), set())
        if not bound_files:
            continue
        output_mappings[_normalize_program_name(output_name)] = {
            "name": output_name,
            "record_variable": record_variable,
            "attribute": int(attribute),
            "value_position": int(value_position) if value_position else None,
            "files": sorted(bound_files),
            "source_line": source.count("\n", 0, match.start()) + 1,
        }

    output_fields = set(output_mappings) | declared_output_fields
    selection_statements = [
        line.strip()
        for line in source.splitlines()
        if re.search(r"\bS?SELECT\b", line, flags=re.IGNORECASE)
        and not line.lstrip().startswith(("*", "!"))
    ]
    side_effects = [
        line.strip()[:300]
        for line in source.splitlines()
        if re.search(r"\b(WRITEU?|MATWRITE|DELETE|EXECUTE|PERFORM)\b", line, flags=re.IGNORECASE)
        and not line.lstrip().startswith(("*", "!"))
    ]
    called_programs = sorted(
        {
            name
            for name in re.findall(
                r"\bCALL\s+(?:@?SUBROUTINE\s+)?[\"']?([A-Z][A-Z0-9_.-]*)",
                source,
                flags=re.IGNORECASE,
            )
        },
        key=str.casefold,
    )
    declaration = re.search(
        r"^\s*(SUBROUTINE|PROGRAM)\b",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return {
        "name": program_name,
        "program_type": declaration.group(1).upper() if declaration else "UNKNOWN",
        "input_parameters": input_parameters,
        "opened_files": opened_files,
        "output_fields": output_fields,
        "output_mappings": output_mappings,
        "declared_output_fields": declared_output_fields,
        "selection_statements": selection_statements,
        "side_effects": side_effects,
        "called_programs": called_programs,
    }

# Normalize SELECT syntax so equivalent predicates can be compared consistently.
def _selection_signature(selection: str | None) -> str:
    if not selection:
        return ""
    normalized = re.sub(r"\s+", " ", selection).strip().upper()
    normalized = re.sub(r"^\s*S?SELECT\s+[A-Z0-9_.-]+\s*", "", normalized)
    return re.sub(r"\s*([=<>(),])\s*", r"\1", normalized)


def _canonical_candidate_identity(path: Path) -> str:
    return code_inventory.canonical_identity(path)


def _candidate_rejection_ids(request: ServiceProgramRequest) -> set[str]:
    values = [
        *getattr(request, "rejected_candidate_ids", []),
        *getattr(request, "rejected_candidates", []),
    ]
    return {
        str(value).strip()
        for value in values
        if str(value).strip()
    }


def _live_dictionary_lineage(universe_file: str, names: list[str]) -> dict[str, object]:
    result: dict[str, object] = {
        "universe_file": universe_file,
        "status": "unavailable",
        "fields": {},
        "limitations": [],
    }
    try:
        with universe_session() as session:
            actual_name = _require_file(session, universe_file)
            fields = _read_dictionary_fields(session, actual_name)
    except (HTTPException, uopy.UOError, OSError, KeyError) as exc:
        result["limitations"].append(
            f"Live dictionary unavailable: {getattr(exc, 'detail', exc.__class__.__name__)}"
        )
        return result

    mapped = {}
    for name in names:
        field = fields.get(str(name).strip().casefold())
        if field:
            mapped[str(name)] = {
                "dictionary_name": str(field["name"]),
                "attribute": int(field["attribute"]),
                "type": str(field["type"]),
                "conversion_code": str(field.get("conversion_code", "")),
                "status": "verified",
                "business_use": "unverified",
            }
        else:
            mapped[str(name)] = {
                "dictionary_name": None,
                "attribute": None,
                "status": "unresolved",
            }
    result.update({
        "status": "verified" if mapped and all(
            item["status"] == "verified" for item in mapped.values()
        ) else "partially_verified",
        "actual_universe_file": actual_name,
        "fields": mapped,
    })
    return result


def _validate_rejection_inventory(
    submitted_ids: set[str],
    submitted_names: set[str],
    candidate_list: list[dict[str, object]],
) -> dict[str, object]:
    known = set()
    aliases = set()
    for candidate in candidate_list:
        canonical = str(candidate.get("canonical_identity") or "").strip()
        display = str(candidate.get("display_name") or "").strip()
        if canonical:
            known.add(canonical)
            aliases.add(canonical.casefold())
        if display:
            aliases.add(display.casefold())
            aliases.add(display.replace("\\", "/").casefold())
    unknown = sorted(
        value
        for value in submitted_ids | submitted_names
        if value.casefold() not in aliases
        and value not in known
    )
    return {
        "status": "valid" if not unknown else "invalid",
        "unknown": unknown,
        "candidate_count": len(candidate_list),
    }


def _semantic_source_lineage(source: str, inventory_name: str = "") -> dict[str, object]:
    analysis = analyze_source(source, inventory_name=inventory_name)
    facts = analysis.get("facts", {})
    assignments: list[dict[str, object]] = []
    for item in analysis.get("assignments", []):
        assignments.append({
            "target": item.get("target"),
            "value": item.get("value"),
            "constant": item.get("constant"),
            "line": item.get("location", {}).get("line"),
        })

    aliases: dict[str, set[str]] = {}
    for item in assignments:
        target = str(item.get("target") or "")
        value = str(item.get("value") or "")
        target_key = _normalize_program_name(target)
        value_key = _normalize_program_name(value)
        if target_key and value_key:
            aliases.setdefault(target_key, set()).add(value_key)
            aliases.setdefault(value_key, set()).add(target_key)

    parameter_locations: dict[str, list[dict[str, object]]] = {}
    for fact in facts.get("inputs", []):
        if fact.get("kind") == "parameter":
            name = str(fact.get("value") or "")
            key = _normalize_program_name(name)
            parameter_locations[key] = [
                {
                    "status": fact.get("status"),
                    "evidence": fact.get("evidence"),
                    "line": fact.get("location", {}).get("line"),
                    "usage": fact.get("details", {}).get("access"),
                }
            ]

    file_operations = []
    for fact in facts.get("files", []):
        file_operations.append({
            "value": fact.get("value"),
            "operation": fact.get("details", {}).get("operation"),
            "handle": fact.get("details", {}).get("handle"),
            "candidate_files": fact.get("details", {}).get("candidate_files", []),
            "resolution_status": fact.get("details", {}).get("resolution_status"),
            "line": fact.get("location", {}).get("line"),
        })

    selections = [
        {
            "value": fact.get("value"),
            "file": fact.get("details", {}).get("file"),
            "line": fact.get("location", {}).get("line"),
        }
        for fact in facts.get("selections", [])
    ]
    response_lineage = []
    response_assignments = [
        item for item in assignments
        if re.search(r"\b(?:RESPONSE|RESPONSEDATA|OUTPUT)\b", str(item.get("target") or ""), re.IGNORECASE)
    ]
    for item in response_assignments:
        target = str(item.get("target") or "")
        value = str(item.get("value") or "")
        value_variables = re.findall(r"[A-Z][A-Z0-9_.-]*", value, re.IGNORECASE)
        response_lineage.append({
            "target": target,
            "value": value,
            "line": item.get("line"),
            "branch_scope": [],
            "source_variables": value_variables,
            "status": "assigned_to_response" if target else "unresolved",
            "final_json_status": (
                "inferred"
                if re.search(r"JSON|RESPONSE|FIELD.VALUE", value, re.IGNORECASE)
                else "unresolved"
            ),
        })
    business_operations = [
        {
            "kind": "file_operation",
            "operation": fact.get("operation"),
            "value": fact.get("value"),
            "line": fact.get("line"),
            "status": fact.get("resolution_status"),
        }
        for fact in file_operations
    ]
    business_operations.extend({
        "kind": "selection",
        "value": item["value"],
        "file": item["file"],
        "line": item["line"],
        "status": "direct",
    } for item in selections)
    return {
        "parse_status": analysis.get("parse_status"),
        "diagnostics": analysis.get("diagnostics", []),
        "assignments": assignments,
        "lineage_events": analysis.get("lineage_events", []),
        "execute_facts": analysis.get("execute_facts", []),
        "response_lineage": response_lineage,
        "business_operations": business_operations,
        "aliases": {
            key: sorted(values, key=str.casefold)
            for key, values in aliases.items()
        },
        "parameter_locations": parameter_locations,
        "file_operations": file_operations,
        "selections": selections,
        "calls": [
            {
                "kind": "call",
                "value": fact.get("value"),
                "target": fact.get("value"),
                "arguments": fact.get("details", {}).get("arguments", []),
                "details": fact.get("details", {}),
                "line": fact.get("location", {}).get("line"),
            }
            for fact in facts.get("calls", [])
        ],
        "outputs": [
            {
                "kind": fact.get("kind"),
                "value": fact.get("value"),
                "status": fact.get("status"),
                "line": fact.get("location", {}).get("line"),
            }
            for fact in facts.get("outputs", [])
        ],
    }


def _eight_input_evidence(
    request: ServiceProgramRequest,
    metadata: dict[str, object],
    source: str,
    exact_selection: bool,
) -> dict[str, object]:
    semantic_lineage = _semantic_source_lineage(source, request.universe_file)
    requested_file = _normalize_program_name(request.universe_file)
    opened_files = {
        _normalize_program_name(str(name))
        for name in metadata["opened_files"]
    }
    available_inputs = {
        _normalize_program_name(str(name))
        for name in metadata["input_parameters"]
    }
    requested_inputs = {
        _normalize_program_name(str(name))
        for name in request.input_parameters
        if str(name).strip()
    }
    available_outputs = {
        _normalize_program_name(str(name))
        for name in metadata["output_fields"]
    }
    requested_outputs = {
        _normalize_program_name(str(name))
        for name in request.required_output_fields
        if str(name).strip()
    }

    evidence = {
        "universe_file": {
            "provided": bool(request.universe_file),
            "matched": requested_file in opened_files,
            "weight": 0.10,
        },
        "http_method": {
            "provided": bool(request.http_method),
            "matched": request.http_method.upper() in {"GET", "POST"},
            "weight": 0.08,
        },
        "input_parameters": {
            "provided": bool(request.input_parameters),
            "weight": 0.20,
            "matched": bool(
                all(
                    name in available_inputs
                    or bool(
                        semantic_lineage["aliases"].get(name)
                        and {
                            _normalize_program_name(alias)
                            for alias in semantic_lineage["aliases"].get(name, [])
                        } & available_inputs
                    )
                    for name in requested_inputs
                )
            ),
            "missing": sorted(
                name
                for name in requested_inputs
                if name not in available_inputs
                and not (
                    semantic_lineage["aliases"].get(name)
                    and {
                        _normalize_program_name(alias)
                        for alias in semantic_lineage["aliases"].get(name, [])
                    } & available_inputs
                )
            ),
        },
        "selection_logic": {
            "provided": bool((request.selection_logic or "").strip()),
            "matched": exact_selection,
            "weight": 0.20,
        },
        "required_output_fields": {
            "provided": bool(request.required_output_fields),
            "weight": 0.20,
            "matched": bool(requested_outputs <= available_outputs),
            "missing": sorted(requested_outputs - available_outputs),
        },
        "response_format": {
            "provided": bool((getattr(request, "response_format", None) or "").strip()),
            "matched": (
                bool(request.response_format)
                and (
                    "RESPONSE" in source.upper()
                    or "OUTPUT.FIELDS" in source.upper()
                )
            ),
            "weight": 0.07,
            "note": "Response format must be verified in generated or adapted source.",
        },
        "expected_record_volume": {
            "provided": bool((getattr(request, "expected_record_volume", None) or "").strip()),
            "matched": (
                bool(request.expected_record_volume)
                and (
                    "READNEXT" in source.upper()
                    or "READ " in source.upper()
                    or "SSELECT" in source.upper()
                    or "SELECT " in source.upper()
                )
            ),
            "weight": 0.07,
            "note": "Record-volume behavior requires bounded source/runtime evidence.",
        },
        "data_access_intent": {
            "provided": bool((request.data_access_intent or "").strip()),
            "weight": 0.08,
            "matched": (
                "read" in (request.data_access_intent or "").casefold()
                and not bool(metadata["side_effects"])
            ) if (request.data_access_intent or "").strip() else None,
        },
    }
    evidence["dependency_evidence"] = {
        "called_programs": sorted(set(metadata["called_programs"])),
        "selection_statements": sorted(set(metadata["selection_statements"])),
        "source_lines": len(source.splitlines()),
    }
    evidence["semantic_lineage"] = semantic_lineage
    parameter_lineage = []
    for parameter in sorted(requested_inputs):
        locations = [
            {
                "line": line_number,
                "evidence": line.strip(),
            }
            for line_number, line in enumerate(source.splitlines(), start=1)
            if re.search(rf"\b{re.escape(parameter)}\b", line, flags=re.IGNORECASE)
        ]
        parameter_lineage.append({
            "requested_parameter": parameter,
            "matched_literal_or_alias": bool(locations),
            "locations": locations[:20],
            "assignment_aliases": [
                {
                    "line": line_number,
                    "target": match.group(1),
                    "source": match.group(2),
                }
                for line_number, line in enumerate(source.splitlines(), start=1)
                for match in [
                    re.match(
                        rf"^\s*([A-Z][A-Z0-9_.-]*)\s*=\s*([A-Z][A-Z0-9_.-]*)",
                        line,
                        flags=re.IGNORECASE,
                    )
                ]
                if match
                and (
                    _normalize_program_name(match.group(1)) == parameter
                    or _normalize_program_name(match.group(2)) == parameter
                )
            ],
        })
    evidence["parameter_lineage"] = parameter_lineage
    output_evidence = []
    for output_name in sorted(requested_outputs):
        locations = [
            {
                "line": line_number,
                "evidence": line.strip(),
            }
            for line_number, line in enumerate(source.splitlines(), start=1)
            if re.search(rf"\b{re.escape(output_name)}\b", line, flags=re.IGNORECASE)
        ]
        output_evidence.append({
            "requested_output": output_name,
            "source_mentions": locations[:20],
            "mapped_output": output_name in available_outputs,
            "confidence": "inferred" if locations else "unresolved",
        })
    evidence["output_evidence"] = output_evidence
    evidence["mvis_context"] = {
        "available": False,
        "status": "unresolved",
        "limitation": "No verified REQUEST/RESPONSE mapping records were found by the existing source and dictionary facilities.",
    }
    evidence["live_dictionary"] = _live_dictionary_lineage(
        request.universe_file,
        [*requested_inputs, *requested_outputs],
    )
    matched_weight = sum(
        float(item["weight"])
        for item in evidence.values()
        if isinstance(item, dict)
        and item.get("provided")
        and item.get("matched") is True
    )
    evidence["eight_input_score"] = {
        "matched_weight": round(matched_weight, 3),
        "maximum_weight": 1.0,
        "weight_breakdown": {
            key: {
                "weight": item["weight"],
                "matched": item.get("matched"),
                "provided": item.get("provided"),
            }
            for key, item in evidence.items()
            if isinstance(item, dict)
            and "weight" in item
        },
    }
    return evidence

# Compare source-backed business-logic candidates before generation.
def _resolve_existing_service_program(request: ServiceProgramRequest) -> dict[str, object]:
    configured_roots = []
    for configured_root in source_roots():
        resolved_root = Path(configured_root).resolve()
        if resolved_root not in configured_roots:
            configured_roots.append(resolved_root)
    available_directories = []
    for configured_root in configured_roots:
        available_directories.extend(code_inventory.find_source_directories(configured_root))
    if not available_directories:
        raise HTTPException(
            status_code=503,
            detail=(
                "UniBasic BP/.BP libraries were not found for the "
                f"{UNIVERSE_ACCOUNT or 'configured'} account."
            ),
        )

    requested_file = _normalize_program_name(request.universe_file.strip())
    requested_method = request.http_method.strip().upper()
    if requested_method not in {"GET", "POST"}:
        raise HTTPException(status_code=422, detail="HTTP method must be GET or POST.")
    requested_input_names = {
        _normalize_program_name(item): item.strip()
        for item in request.input_parameters
        if item.strip()
    }
    requested_output_names = {
        _normalize_program_name(item): item.strip()
        for item in request.required_output_fields
        if item.strip()
    }
    requested_inputs = set(requested_input_names)
    requested_outputs = set(requested_output_names)
    selection_file_match = re.search(
        r"\bSELECT\s+([A-Z0-9_.-]+)",
        request.selection_logic or "",
        flags=re.IGNORECASE,
    )
    selection_file_matches = (
        selection_file_match is None
        or _normalize_program_name(selection_file_match.group(1)) == requested_file
    )
    if not selection_file_matches:
        return {
            "status": "invalid_requirement",
            "message": "The requested SELECT names a different UniVerse file; no existing implementation can be treated as equivalent.",
            "programs": [],
            "comparison_report": [{
                "candidate": "No suitable match",
                "match_to_requirement": "The requested SELECT file differs from the requested UniVerse file.",
                "recommendation": "Correct the requirement before considering reuse or generating a new implementation.",
                "candidate_type": "invalid_requirement",
            }],
        }

    requested_selection = _selection_signature(request.selection_logic)
    rejected_ids = _candidate_rejection_ids(request)
    candidate_sources: list[dict[str, object]] = []
    callers_by_program: dict[str, set[str]] = {}
    candidate_entries = []
    seen_candidate_paths = set()
    for configured_root in configured_roots:
        for directory, path in code_inventory.iter_source_files(configured_root):
            resolved_path = path.resolve()
            if resolved_path in seen_candidate_paths:
                continue
            seen_candidate_paths.add(resolved_path)
            candidate_entries.append((configured_root, directory, path))

    for source_root, directory, path in candidate_entries:
        try:
            if path.stat().st_size > 1_000_000:
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.exception("Unable to read UniBasic program %s", path)
            continue

        canonical_identity = _canonical_candidate_identity(path)
        try:
            display_name = path.relative_to(source_root).as_posix()
        except ValueError:
            display_name = str(path)
        canonical_hash = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
        metadata = _program_source_metadata(source, path.name)
        for called_program in metadata["called_programs"]:
            callers_by_program.setdefault(_normalize_program_name(called_program), set()).add(
                str(metadata["name"])
            )
        if requested_file in metadata["opened_files"]:
            available_inputs = {
                _normalize_program_name(item)
                for item in metadata["input_parameters"]
            }
            source_output_mappings = metadata["output_mappings"]
            available_outputs = set(metadata["declared_output_fields"])
            if source_output_mappings:
                available_outputs.update(
                    output_name
                    for output_name, mapping in source_output_mappings.items()
                    if requested_file in mapping["files"]
                )
            else:
                available_outputs.update(metadata["output_fields"])
            covered_inputs = requested_inputs & available_inputs
            covered_outputs = requested_outputs & available_outputs
            selection_input_bindings = {
                _normalize_program_name(field_name): input_name
                for statement in metadata["selection_statements"]
                for field_name, input_name in re.findall(
                    r"\b([A-Z][A-Z0-9_.-]*)\s*(?:=|<>|>=|<=|>|<)\s*"
                    r"([A-Z][A-Z0-9_.-]*)\b",
                    statement,
                    flags=re.IGNORECASE,
                )
                if _normalize_program_name(input_name) in requested_inputs
            }
            matched_output_labels = {
                name: (
                    f"{metadata['output_mappings'][name]['name']}({selection_input_bindings[name]})"
                    if name in metadata["output_mappings"] and name in selection_input_bindings
                    else requested_output_names[name]
                )
                for name in covered_outputs
            }
            missing_inputs = sorted(
                (requested_input_names[name] for name in requested_inputs - available_inputs),
                key=str.casefold,
            )
            missing_outputs = sorted(
                (requested_output_names[name] for name in requested_outputs - available_outputs),
                key=str.casefold,
            )
            selection_input_refs = {
                _normalize_program_name(value)
                for value in re.findall(
                    r"=\s*([A-Z][A-Z0-9_.-]*)",
                    request.selection_logic or "",
                    flags=re.IGNORECASE,
                )
                if _normalize_program_name(value) in requested_inputs
            }
            missing_selection_inputs = sorted(
                (requested_input_names[name] for name in selection_input_refs - available_inputs),
                key=str.casefold,
            )
            selection_signatures = [
                _selection_signature(statement)
                for statement in metadata["selection_statements"]
            ]
            exact_selection = bool(requested_selection) and requested_selection in selection_signatures
            selection_terms = {
                _normalize_program_name(token)
                for token in re.findall(r"[A-Z][A-Z0-9_.-]*", request.selection_logic or "", re.IGNORECASE)
            } - {"SELECT", "SSELECT", "WITH", "AND", "OR", "BY", requested_file}
            source_terms = {
                _normalize_program_name(token)
                for statement in metadata["selection_statements"]
                for token in re.findall(r"[A-Z][A-Z0-9_.-]*", statement, re.IGNORECASE)
            }
            filter_overlap = selection_terms & source_terms
            callable_subroutine = metadata["program_type"] == "SUBROUTINE"
            all_outputs_known = bool(requested_outputs) and requested_outputs <= available_outputs
            inputs_covered = requested_inputs <= available_inputs
            side_effects = list(metadata["side_effects"])
            called_programs = list(metadata["called_programs"])
            read_only = not side_effects and not called_programs

            if callable_subroutine and exact_selection and inputs_covered and all_outputs_known and read_only:
                candidate_type = "exact_business_logic"
                recommendation = "Wrap this read-only subroutine with MVIS if its calling contract and permissions are compatible."
                score = 0.9
            elif (
                covered_inputs or covered_outputs or filter_overlap
            ):
                candidate_type = "partial_reuse"
                recommendation = "Review the inspected source and dependencies; reuse selected logic or extend only after confirming behavior and caller impact."
                score = (
                    0.2
                    + 0.15 * bool(covered_inputs)
                    + 0.15 * bool(covered_outputs)
                    + 0.1 * bool(filter_overlap)
                )
            else:
                continue

            candidate_evidence = _eight_input_evidence(
                request,
                metadata,
                source,
                exact_selection,
            )
            evidence_score = float(
                candidate_evidence["eight_input_score"]["matched_weight"]
            )
            score = min(1.0, score + 0.10 * evidence_score)

            candidate_sources.append({
                "candidate_type": candidate_type,
                "score": round(float(score), 3),
                "match_status": (
                    "exact_match" if candidate_type == "exact_business_logic"
                    else "strong_match" if score >= 0.55
                    else "partial_match" if score >= 0.30
                    else "insufficient_evidence"
                ),
                "confidence": (
                    "direct" if candidate_type == "exact_business_logic"
                    else "inferred" if score >= 0.30
                    else "unresolved"
                ),
                "match_classification": (
                    "exact" if candidate_type == "exact_business_logic"
                    else "strong" if score >= 0.55
                    else "partial" if score >= 0.30
                    else "weak"
                ),
                "program_name": str(metadata["name"]),
                "program_type": metadata["program_type"],
                "source_file": path.name,
                "library": directory.name,
                "display_name": display_name,
                "canonical_identity": canonical_identity,
                "content_hash": code_inventory.content_hash(path),
                "identity_hash": canonical_hash,
                "evidence": candidate_evidence,
                "match_to_requirement": (
                    "Same database file, SELECT predicate, required inputs, and declared output fields."
                    if candidate_type == "exact_business_logic"
                    else (
                        f"Related source: {len(covered_inputs)} input(s), {len(covered_outputs)} output field(s), "
                        f"{len(filter_overlap)} selection term(s) overlap; exact behavior is not established."
                    )
                ),
                "recommendation": recommendation,
                "dependencies": {
                    "files": sorted(metadata["opened_files"]),
                    "programs": called_programs,
                },
                "analysis_note": (
                    "Static source inspection only; runtime behavior, permissions, and performance are unverified. "
                    "Called programs are not treated as safe until their behavior is inspected."
                ),
                "selection_statements": metadata["selection_statements"],
                "selection_logic_matches": exact_selection,
                "selection_logic_review_required": bool(request.selection_logic),
                "matched_input_parameters": sorted(
                    (requested_input_names[name] for name in covered_inputs),
                    key=str.casefold,
                ),
                "matched_output_fields": sorted(
                    matched_output_labels.values(),
                    key=str.casefold,
                ),
                "output_mappings": {
                    source_output_mappings[name]["name"]: {
                        **source_output_mappings[name],
                        "selection_input": selection_input_bindings.get(name),
                    }
                    for name in covered_outputs
                    if name in source_output_mappings
                },
                "declared_output_fields": sorted(available_outputs),
                "missing_input_parameters": missing_inputs,
                "missing_output_fields": missing_outputs,
                "missing_selection_inputs": missing_selection_inputs,
                "selection_file_matches": selection_file_matches,
                "side_effects": side_effects,
                "read_only": read_only,
                "source": source[:60_000],
                "source_truncated": len(source) > 60_000,
                "_name": str(metadata["name"]),
            })

    for candidate in candidate_sources:
        candidate["callers"] = sorted(
            callers_by_program.get(_normalize_program_name(str(candidate["_name"])), set()),
            key=str.casefold,
        )
        if candidate["side_effects"]:
            candidate["recommendation"] = (
                "Do not reuse as a read-only service: source contains write/delete or external-execution operations. "
                + str(candidate["recommendation"])
            )
        elif candidate["dependencies"]["programs"]:
            candidate["recommendation"] = (
                "Inspect called programs for side effects before reuse; transitive behavior is not established. "
                + str(candidate["recommendation"])
            )
        candidate.pop("_name")

    candidate_sources.sort(
        key=lambda candidate: (
            -float(candidate["score"]),
            str(candidate["display_name"]).casefold(),
        )
    )
    unfiltered_candidates = list(candidate_sources)
    directory_discovery = {
        str(root): code_inventory.discover_source_directory_relationships(root)
        for root in configured_roots
        if root.is_dir()
    }
    top_candidates = [
        candidate
        for candidate in candidate_sources
        if (
            candidate.get("canonical_identity") not in rejected_ids
            and str(candidate.get("display_name", "")).casefold()
            not in {value.casefold() for value in rejected_ids}
        )
    ]
    report = [
        {
            "candidate": candidate["display_name"],
            "match_to_requirement": candidate["match_to_requirement"],
            "recommendation": candidate["recommendation"],
            "candidate_type": candidate["candidate_type"],
        }
        for candidate in top_candidates
    ]

    exact_candidates = [
        candidate for candidate in top_candidates
        if candidate["candidate_type"] == "exact_business_logic"
        and candidate["read_only"]
    ]
    if exact_candidates:
        selected_program = exact_candidates[0]
        return {
            **selected_program,
            "status": "reuse",
            "message": "A source-inspected equivalent implementation was found. Review its source and static limitations before reuse.",
            "programs": top_candidates,
            "candidate_list_before_rejection": unfiltered_candidates,
            "directory_discovery": directory_discovery,
            "directory_discovery": directory_discovery,
            "rejected_candidates_current_request": [
                candidate for candidate in unfiltered_candidates
                if (
                    candidate.get("canonical_identity") in rejected_ids
                    or str(candidate.get("display_name", "")).casefold()
                    in {value.casefold() for value in rejected_ids}
                )
            ],
            "selected_program_index": top_candidates.index(selected_program),
            "comparison_report": report,
        }

    if top_candidates:
        return {
            **top_candidates[0],
            "status": "review_required",
            "message": "Related implementations were found, but source inspection did not establish equivalent business logic. Review candidates before deciding to reuse, extend, or generate.",
            "programs": top_candidates,
            "candidate_list_before_rejection": unfiltered_candidates,
            "directory_discovery": directory_discovery,
            "rejected_candidates_current_request": [
                candidate for candidate in unfiltered_candidates
                if (
                    candidate.get("canonical_identity") in rejected_ids
                    or str(candidate.get("display_name", "")).casefold()
                    in {value.casefold() for value in rejected_ids}
                )
            ],
            "selected_program_index": 0,
            "comparison_report": report,
        }

    return {
        "status": "no_match",
        "message": "No sufficiently related source implementation was found for the requested file, method, inputs, outputs, and selection logic.",
        "programs": [],
        "candidate_list_before_rejection": unfiltered_candidates,
        "rejected_candidates_current_request": [
            candidate for candidate in unfiltered_candidates
            if (
                candidate.get("canonical_identity") in rejected_ids
                or str(candidate.get("display_name", "")).casefold()
                in {value.casefold() for value in rejected_ids}
            )
        ],
        "comparison_report": [{
            "candidate": "No suitable match",
            "match_to_requirement": "No relevant database routine or partially overlapping implementation was found in BP/.BP source.",
            "recommendation": "Generate a new service after catalog validation.",
            "candidate_type": "no_match",
        }],
    }

# Parse selection conditions into file and field/value pairs for validation.
def _parse_equality_selection(
    selection_logic: str,
) -> tuple[str, list[tuple[str, str]]] | None:
    parsed = _parse_program_selection(selection_logic)
    if not parsed:
        return None
    select_file, conditions = parsed
    return select_file, [(field_name, value) for field_name, value, _ in conditions]

# Parse supported UniBasic SELECT predicates and their AND/OR connectors.
def _parse_program_selection(
    selection_logic: str,
) -> tuple[str, list[tuple[str, str, str]]] | None:
    header = re.match(
        r"\s*SELECT\s+([A-Z0-9_.-]+)\s+WITH\s+",
        selection_logic,
        flags=re.IGNORECASE,
    )
    if not header:
        return None

    select_file = header.group(1)
    remainder = selection_logic[header.end():].strip()
    position = 0
    joiner = ""
    conditions: list[tuple[str, str, str]] = []
    condition_pattern = re.compile(
        r'\s*([A-Z0-9_.@-]+)\s*=\s*(?:"([^"\r\n]*)"|\'([^\'\r\n]*)\'|([A-Z0-9_./:+-]+))',
        flags=re.IGNORECASE,
    )
    connector_pattern = re.compile(
        r"\s+(AND|OR)\s+(?:SELECT\s+([A-Z0-9_.-]+)\s+)?(?:WITH\s+)?",
        flags=re.IGNORECASE,
    )
    while position < len(remainder):
        condition = condition_pattern.match(remainder, position)
        if not condition:
            return None
        field_name = condition.group(1)
        value = next(
            (part for part in condition.groups()[1:] if part is not None),
            "",
        )
        if not value.strip() or not re.fullmatch(r"[A-Za-z0-9_./:+ -]+", value):
            return None
        conditions.append((field_name, value, joiner))
        position = condition.end()
        if position == len(remainder):
            break
        connector = connector_pattern.match(remainder, position)
        if not connector:
            return None
        repeated_file = connector.group(2)
        if repeated_file and _normalize_program_name(repeated_file) != _normalize_program_name(select_file):
            return None
        joiner = connector.group(1).upper()
        position = connector.end()

    return (select_file, conditions) if conditions else None

# Convert UniVerse field names to lower camel-case JSON property names.
def _json_field_name(field_name: str) -> str:
    if field_name.strip().upper() == "@ID":
        return "id"
    parts = [part for part in re.split(r"[._\-\s]+", field_name) if part]
    if not parts:
        return field_name
    return parts[0].lower() + "".join(part[:1].upper() + part[1:].lower() for part in parts[1:])

# Rename identifiers in executable code without changing comments or string values.
def _replace_unibasic_identifiers(
    source: str,
    replacements: dict[str, str],
) -> str:
    if not replacements:
        return source
    alternatives = "|".join(
        re.escape(name)
        for name in sorted(replacements, key=len, reverse=True)
    )
    identifier_pattern = re.compile(
        rf"(?<![A-Za-z0-9_.-])(?:{alternatives})(?![A-Za-z0-9_.-])",
        flags=re.IGNORECASE,
    )

    # Apply identifier replacement only to code outside quoted string literals.
    def replace_code(line: str) -> str:
        if line.lstrip().startswith(("*", "!")):
            return line
        result: list[str] = []
        position = 0
        while position < len(line):
            quote_index = next(
                (index for index in range(position, len(line)) if line[index] in {"'", '"'}),
                None,
            )
            code_end = len(line) if quote_index is None else quote_index
            result.append(
                identifier_pattern.sub(
                    lambda match: replacements[match.group(0).casefold()],
                    line[position:code_end],
                )
            )
            if quote_index is None:
                break
            quote = line[quote_index]
            string_end = quote_index + 1
            while string_end < len(line):
                if line[string_end] == quote:
                    if string_end + 1 < len(line) and line[string_end + 1] == quote:
                        string_end += 2
                        continue
                    string_end += 1
                    break
                string_end += 1
            result.append(line[quote_index:string_end])
            position = string_end
        return "".join(result)

    return "\n".join(replace_code(line) for line in source.split("\n"))

def _adapt_static_selection(
    source: str,
    universe_file: str,
    selection_logic: str,
) -> tuple[str, dict[str, object]]:
    parsed = _parse_program_selection(selection_logic)
    if not parsed:
        return source, {
            "status": "unresolved",
            "reason": "The requested selection is not in a supported explicit condition form.",
        }
    requested_file, conditions = parsed
    if _normalize_program_name(requested_file) != _normalize_program_name(universe_file):
        return source, {
            "status": "conflicting",
            "reason": "The requested and candidate UniVerse file identities differ.",
        }

    predicate_parts = []
    joiner = ""
    for field_name, value, condition_joiner in conditions:
        if condition_joiner:
            joiner = condition_joiner
        predicate = f"{field_name} = {value}"
        predicate_parts.append((joiner, predicate))
        joiner = ""

    predicate = " ".join(
        f"{part_joiner} {predicate}" if part_joiner else predicate
        for part_joiner, predicate in predicate_parts
    ).strip()
    replacement = f"SELECT {requested_file} WITH {predicate}"
    lines = source.splitlines()
    replaced = False
    adapted_lines = []
    for line in lines:
        if re.match(r"^\s*SELECT\s+", line, flags=re.IGNORECASE):
            adapted_lines.append(re.sub(r"^(\s*)SELECT.*$", rf"\1{replacement}", line))
            replaced = True
        else:
            adapted_lines.append(line)
    if not replaced:
        header_index = next(
            (
                index
                for index, line in enumerate(adapted_lines)
                if re.match(r"^\s*OPEN\b", line, flags=re.IGNORECASE)
            ),
            next(
                (
                    index
                    for index, line in enumerate(adapted_lines)
                    if re.match(r"^\s*SUBROUTINE\b", line, flags=re.IGNORECASE)
                ),
                0,
            ),
        )
        adapted_lines.insert(header_index + 1, f"      {replacement}")
        replaced = True

    return "\n".join(adapted_lines), {
        "status": "implemented",
        "replacement": replacement,
        "conditions": len(conditions),
    }


# Make an in-memory preview copy, adapting static selection and output projection.
def _copy_candidate_with_outputs(
    source: str,
    request: CandidateSourceCopyRequest,
    universe_file: str,
    dictionary_fields: dict[str, dict[str, str | int]],
) -> dict[str, str]:
    if request.response_format not in {"Single JSON object", "JSON array"}:
        raise HTTPException(status_code=422, detail="Choose Single JSON object or JSON array.")
    source, selection_adaptation = _adapt_static_selection(
        source,
        universe_file,
        request.selection_logic,
    )

    header = re.search(
        r"^\s*(SUBROUTINE)\s+([A-Z0-9_. -]+)(?:\s*\(([^)]*)\))?\s*$",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    if not header:
        raise HTTPException(status_code=422, detail="The selected source has no supported SUBROUTINE declaration.")

    formal_parameters = [
        parameter.strip()
        for parameter in (header.group(3) or "").split(",")
        if parameter.strip()
    ]
    requested_inputs = [parameter.name.strip() for parameter in request.input_parameters]
    requested_input_names = {
        _normalize_program_name(parameter_name)
        for parameter_name in requested_inputs
    }
    for parameter_name in requested_inputs:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", parameter_name):
            raise HTTPException(
                status_code=422,
                detail=f"Input '{parameter_name}' is not a supported UniBasic parameter name.",
            )
        if _normalize_program_name(parameter_name) == "RESPONSE":
            raise HTTPException(status_code=422, detail="RESPONSE is reserved for the generated output parameter.")
    if len(requested_input_names) != len(requested_inputs):
        raise HTTPException(status_code=422, detail="Input parameters must be unique.")

    existing_inputs = [
        parameter
        for parameter in formal_parameters
        if _normalize_program_name(parameter) != "RESPONSE"
    ]
    replacements = {}
    if len(existing_inputs) <= len(requested_inputs):
        existing_input_names = {
            _normalize_program_name(parameter)
            for parameter in existing_inputs
        }
        unmatched_requested = [
            parameter
            for parameter in requested_inputs
            if _normalize_program_name(parameter) not in existing_input_names
        ]
        unmatched_existing = [
            parameter
            for parameter in existing_inputs
            if _normalize_program_name(parameter) not in requested_input_names
        ]
        replacements = {
            old_name.casefold(): new_name
            for old_name, new_name in zip(unmatched_existing, unmatched_requested)
            if old_name.casefold() != new_name.casefold()
        }
        source = _replace_unibasic_identifiers(source, replacements)

    updated_inputs = list(requested_inputs)
    updated_inputs.append("RESPONSE")
    header = re.search(
        r"^\s*(SUBROUTINE)\s+([A-Z0-9_. -]+)(?:\s*\(([^)]*)\))?\s*$",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    if not header:
        raise HTTPException(status_code=422, detail="Unable to update the selected source signature.")
    signature = (
        f"{header.group(1)} {header.group(2).strip()}"
        f"({', '.join(updated_inputs)})"
    )
    source = source[:header.start()] + signature + source[header.end():]

    active_source = "\n".join(
        line for line in source.splitlines()
        if not line.lstrip().startswith(("*", "!"))
    )
    open_handles = {
        handle.upper(): _normalize_program_name(opened_file)
        for opened_file, handle in re.findall(
            r"\bOPEN(?:\s+DICT)?\s+[\"']?([A-Z0-9_.-]+)[\"']?\s+TO\s+([A-Z][A-Z0-9_.-]*)",
            active_source,
            flags=re.IGNORECASE,
        )
    }
    requested_file = _normalize_program_name(universe_file)
    target_reads: list[tuple[str, str]] = []
    for record_variable, handle, record_id in re.findall(
        r"\bREADU?\s+([A-Z][A-Z0-9_.-]*)\s+FROM\s+([A-Z][A-Z0-9_.-]*)\s*,\s*"
        r"([A-Z][A-Z0-9_.-]*)",
        active_source,
        flags=re.IGNORECASE,
    ):
        if open_handles.get(handle.upper()) == requested_file:
            target_reads.append((record_variable, record_id))
    distinct_target_reads = list(dict.fromkeys(target_reads))
    if len(distinct_target_reads) > 1 and len({
        record_variable.casefold()
        for record_variable, _ in distinct_target_reads
    }) == 1:
        distinct_target_reads = distinct_target_reads[:1]

    field_names: list[str] = []
    field_attributes: list[int] = []
    for requested_name in request.required_output_fields:
        field = dictionary_fields.get(requested_name.strip().casefold())
        if field is None:
            raise HTTPException(
                status_code=422,
                detail=f"Output field '{requested_name}' was not found in the live dictionary.",
            )
        if field["type"] != "D" or int(field["attribute"]) < 0:
            raise HTTPException(
                status_code=422,
                detail=f"Output field '{requested_name}' is not a physical data field supported by generation.",
            )
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", str(field["name"])):
            raise HTTPException(
                status_code=422,
                detail=f"Output field '{requested_name}' has an unsupported UniVerse field name.",
            )
        attribute = int(field["attribute"])
        field_names.append(str(field["name"]))
        field_attributes.append(attribute)

    existing_output_values = re.findall(
        r"\bOUTPUT\.FIELDS\s*<\s*(\d+)\s*>\s*=\s*([^\r\n]+)",
        active_source,
        flags=re.IGNORECASE,
    )
    if len(distinct_target_reads) > 1:
        derived_input_keys = set()
        for parameter in requested_inputs:
            derived_input_keys.update(
                left
                for left in re.findall(
                    rf"\b([A-Z][A-Z0-9_.-]*)\s*=\s*{re.escape(parameter)}\b",
                    active_source,
                    flags=re.IGNORECASE,
                )
            )
            derived_input_keys.update(
                right
                for right in re.findall(
                    rf"\b{re.escape(parameter)}\s*=\s*([A-Z][A-Z0-9_.-]*)\b",
                    active_source,
                    flags=re.IGNORECASE,
                )
            )
        read_scores = {}
        for candidate_variable, candidate_id in distinct_target_reads:
            field_reference_score = sum(
                len(re.findall(
                    rf"\b{re.escape(candidate_variable)}\s*<\s*{attribute}\s*(?:,\s*\d+\s*)?>",
                    active_source,
                    flags=re.IGNORECASE,
                ))
                for attribute in field_attributes
                if attribute > 0
            )
            projection_score = sum(
                1
                for _, expression in existing_output_values
                if expression.strip().split(";*", 1)[0].strip().upper() == candidate_id.upper()
                or re.match(
                    rf"^\s*{re.escape(candidate_variable)}\s*<",
                    expression,
                    flags=re.IGNORECASE,
                )
            )
            direct_input_score = sum(
                1
                for parameter in requested_inputs
                if _normalize_program_name(parameter)
                == _normalize_program_name(candidate_id)
            )
            derived_input_score = sum(
                1
                for parameter in derived_input_keys
                if _normalize_program_name(parameter)
                == _normalize_program_name(candidate_id)
            )
            read_scores[(candidate_variable, candidate_id)] = (
                direct_input_score,
                derived_input_score,
                projection_score,
                field_reference_score,
            )
        highest_score = max(read_scores.values(), default=(0, 0, 0, 0))
        best_reads = [
            read
            for read, score in read_scores.items()
            if score == highest_score and score != (0, 0, 0, 0)
        ]
        if len(best_reads) == 1:
            distinct_target_reads = best_reads
    if len(distinct_target_reads) != 1:
        raise HTTPException(
            status_code=422,
            detail=(
                "The selected source must contain exactly one unambiguous READ of the requested UniVerse file "
                "to map outputs safely."
            ),
        )
    record_variable, record_id = distinct_target_reads[0]
    record_id_expression = record_id
    output_names_by_index = {
        int(index): name
        for index, name in re.findall(
            r"\bFIELD\.NAMES\s*<\s*(\d+)\s*>\s*=\s*[\"']([^\"']+)[\"']",
            active_source,
            flags=re.IGNORECASE,
        )
    }
    for output_index, expression in existing_output_values:
        output_name = output_names_by_index.get(int(output_index), "")
        normalized_output_name = _normalize_program_name(output_name)
        value_expression = expression.split(";*", 1)[0].strip()
        if normalized_output_name == "ID" or normalized_output_name.endswith("ID"):
            derived_from_record_id = any(
                _normalize_program_name(value_expression)
                == _normalize_program_name(candidate_id)
                or re.search(
                    rf"\b{re.escape(value_expression)}\s*=\s*{re.escape(candidate_id)}\b",
                    active_source,
                    flags=re.IGNORECASE,
                )
                for _, candidate_id in target_reads
            )
            if value_expression and value_expression != '""' and derived_from_record_id:
                record_id_expression = value_expression
                break
    fields = [
        (
            field_name,
            record_id_expression if attribute == 0 else f"{record_variable}<{attribute}>",
        )
        for field_name, attribute in zip(field_names, field_attributes)
    ]

    lines = source.splitlines()
    header_line_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.match(r"^\s*SUBROUTINE\b", line, flags=re.IGNORECASE)
        ),
        None,
    )
    if header_line_index is None:
        raise HTTPException(status_code=422, detail="The selected source has no supported SUBROUTINE declaration.")
    required_input_guards: list[str] = []
    for parameter in request.input_parameters:
        if not parameter.required:
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", parameter.name):
            raise HTTPException(
                status_code=422,
                detail=f"Required input '{parameter.name}' is not a supported UniBasic parameter name.",
            )
        already_validated = re.search(
            rf"\bIF\s+TRIM\s*\(\s*{re.escape(parameter.name)}\s*\)\s*=\s*['\"]{{2}}",
            source,
            flags=re.IGNORECASE,
        )
        if already_validated:
            continue
        required_input_guards.extend(
            [
                f"      IF TRIM({parameter.name}) = '' THEN",
                (
                    f"""         RESPONSE = '{{"data":null,"error":"Validation error: {parameter.name} is required"}}'"""
                ),
                "         RETURN",
                "      END",
            ]
        )
    if required_input_guards:
        lines[header_line_index + 1:header_line_index + 1] = required_input_guards

    marker_indexes = [
        index
        for index, line in enumerate(lines)
        if re.match(r"^\s*OUTPUT\.FIELDS\s*=\s*[\"']{2}\s*$", line, flags=re.IGNORECASE)
    ]
    marker_index = None
    if marker_indexes:
        marker_index = max(
            marker_indexes,
            key=lambda index: (
                sum(
                    1
                    for line in lines[index + 1:next(
                        (candidate for candidate in marker_indexes if candidate > index),
                        len(lines),
                    )]
                    if re.match(
                        r"^\s*(?:OUTPUT\.FIELDS|FIELD\.NAMES)\s*<\s*\d+\s*>",
                        line,
                        flags=re.IGNORECASE,
                    )
                ),
                index,
            ),
        )
    if marker_index is None:
        target_read_index = next(
            (
                index
                for index, line in enumerate(lines)
                if (read_match := re.match(
                    r"^\s*READU?\s+([A-Z][A-Z0-9_.-]*)\s+FROM\s+([A-Z][A-Z0-9_.-]*)\s*,\s*"
                    r"([A-Z][A-Z0-9_.-]*)",
                    line,
                    flags=re.IGNORECASE,
                ))
                and read_match.group(1).casefold() == record_variable.casefold()
                and read_match.group(3).casefold() == record_id.casefold()
                and open_handles.get(read_match.group(2).upper()) == requested_file
            ),
            None,
        )
        if target_read_index is None:
            raise HTTPException(
                status_code=422,
                detail="The selected source has no supported READ location for inserting output fields.",
            )
        indentation = re.match(r"^(\s*)", lines[target_read_index]).group(1)
        marker_index = target_read_index + 1
        lines.insert(marker_index, f'{indentation}OUTPUT.FIELDS = ""')

    indentation = re.match(r"^(\s*)", lines[marker_index]).group(1)
    output_block = [f'{indentation}OUTPUT.FIELDS = ""']
    for index, (field_name, value_expression) in enumerate(fields, start=1):
        output_block.append(f"{indentation}OUTPUT.FIELDS<{index}> = {value_expression}")
    for index, (field_name, _) in enumerate(fields, start=1):
        output_block.append(
            f'{indentation}FIELD.NAMES<{index}> = "{_json_field_name(field_name)}"'
        )

    block_end = marker_index + 1
    while block_end < len(lines):
        current_line = lines[block_end]
        if re.match(r"^\s*(?:RETURN|REPEAT)\b", current_line, flags=re.IGNORECASE):
            break
        if re.match(r"^\s*[A-Z][A-Z0-9_.-]*\s*:\s*\*?", current_line, flags=re.IGNORECASE):
            break
        block_end += 1

    lines = lines[:block_end] + [
    line
    for line in lines[block_end:]
    if not (
        re.search(r"\bRESPONSE\s*=", line, flags=re.IGNORECASE)
        and not re.search(r"error|validation|unable|not found|database", line, flags=re.IGNORECASE)
    )
    ]

    readnext_index = next(
        (
            index
            for index, line in enumerate(lines[:marker_index])
            if re.search(r"\bREADNEXT\b", line, flags=re.IGNORECASE)
        ),
        None,
    )
    loop_start = None
    loop_end = None
    if readnext_index is not None:
        loop_start = next(
            (
                index
                for index in range(readnext_index - 1, -1, -1)
                if re.match(r"^\s*LOOP\b", lines[index], flags=re.IGNORECASE)
            ),
            None,
        )
        if loop_start is not None:
            loop_end = next(
                (
                    index
                    for index in range(block_end, len(lines))
                    if re.match(r"^\s*REPEAT\b", lines[index], flags=re.IGNORECASE)
                ),
                None,
            )
            if loop_end is None:
                loop_start = None

    array_response = request.response_format == "JSON array"
    serializer: list[str] = []
    if array_response:
        if loop_start is None:
            serializer.append(f"{indentation}RESPONSE = '{{\"data\":['")
            serializer.append(f"{indentation}MATCH.COUNT = 0")
        else:
            lines[loop_start:loop_start] = [
                f"{indentation}RESPONSE = '{{\"data\":['",
                f"{indentation}MATCH.COUNT = 0",
            ]
            marker_index += 2
            block_end += 2
            if loop_end is not None:
                loop_end += 2
        serializer.extend(
            [
                f"{indentation}IF MATCH.COUNT > 0 THEN RESPONSE = RESPONSE:','",
                f"{indentation}MATCH.COUNT = MATCH.COUNT + 1",
                f"{indentation}RESPONSE = RESPONSE:'{{'",
            ]
        )
    else:
        if loop_start is None:
            serializer.append(f"{indentation}RESPONSE = '{{\"data\":'")
        else:
            lines[loop_start:loop_start] = [f"{indentation}RESPONSE = '{{\"data\":'"]
            marker_index += 1
            block_end += 1
            if loop_end is not None:
                loop_end += 1
        serializer.append(f"{indentation}RESPONSE = RESPONSE:'{{'")

    for index, (field_name, _) in enumerate(fields, start=1):
        if index > 1:
            serializer.append(f"{indentation}RESPONSE = RESPONSE:','")
        serializer.extend(
            [
                f"{indentation}FIELD.VALUE = OUTPUT.FIELDS<{index}>",
                f"{indentation}GOSUB ESCAPE.FIELD",
                (
                    f"""{indentation}RESPONSE = RESPONSE:'"{_json_field_name(field_name)}":"':FIELD.VALUE:'"'"""
                ),
            ]
        )
    serializer.append(f"{indentation}RESPONSE = RESPONSE:'}}'")
    if loop_start is not None and not array_response:
        serializer.append(f"{indentation}EXIT")

    lines[marker_index:block_end] = [*output_block, *serializer]
    if loop_start is None:
        close_response = (
            f'{indentation}RESPONSE = RESPONSE:\'],"error":null}}\''
            if array_response
            else f"{indentation}RESPONSE = RESPONSE:',\"error\":null}}'"
        )
        lines.insert(marker_index + len(output_block) + len(serializer), close_response)
    else:
        loop_end = next(
            (
                index
                for index in range(marker_index + len(output_block) + len(serializer), len(lines))
                if re.match(r"^\s*REPEAT\b", lines[index], flags=re.IGNORECASE)
            ),
            None,
        )
        if loop_end is None:
            raise HTTPException(
                status_code=422,
                detail="The selected source contains READNEXT but no matching REPEAT for response generation.",
            )
        close_response = (
            f'{indentation}RESPONSE = RESPONSE:\'],"error":null}}\''
            if array_response
            else f"{indentation}RESPONSE = RESPONSE:',\"error\":null}}'"
        )
        lines.insert(loop_end + 1, close_response)

    if not re.search(r"^\s*ESCAPE\.FIELD\s*:\s*\*", "\n".join(lines), flags=re.IGNORECASE | re.MULTILINE):
        end_index = next(
            (
                index
                for index in range(len(lines) - 1, -1, -1)
                if re.match(r"^\s*END\s*$", lines[index], flags=re.IGNORECASE)
            ),
            None,
        )
        if end_index is None:
            raise HTTPException(
                status_code=422,
                detail="The selected source has no program END for adding the required JSON-escaping routine.",
            )
        escape_routine = [
            "ESCAPE.FIELD:*",
            "      ESCAPED.VALUE = ''",
            "      FOR CHAR.NO = 1 TO LEN(FIELD.VALUE)",
            "         ONE.CHAR = FIELD.VALUE[CHAR.NO, 1]",
            "         BEGIN CASE",
            "            CASE ONE.CHAR = CHAR(34)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):CHAR(34)',
            "            CASE ONE.CHAR = CHAR(92)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):CHAR(92)',
            "            CASE ONE.CHAR = CHAR(10)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"n"',
            "            CASE ONE.CHAR = CHAR(13)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"r"',
            "            CASE ONE.CHAR = CHAR(9)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"t"',
            "            CASE 1",
            "               ESCAPED.VALUE = ESCAPED.VALUE:ONE.CHAR",
            "         END CASE",
            "      NEXT CHAR.NO",
            "      FIELD.VALUE = ESCAPED.VALUE",
            "      RETURN",
        ]
        lines[end_index:end_index] = escape_routine

    copied_program_name = f"{header.group(2).strip()}.PREVIEW"
    transformed_source = "\n".join(lines)
    transformed_source, replaced_header = re.subn(
        rf"(\bSUBROUTINE\s+){re.escape(header.group(2).strip())}\b",
        rf"\g<1>{copied_program_name}",
        transformed_source,
        count=1,
        flags=re.IGNORECASE,
    )
    if not replaced_header:
        raise HTTPException(status_code=422, detail="Unable to rename the in-memory preview copy.")
    return {
        "program_name": copied_program_name,
        "source": transformed_source,
        "selection_adaptation": selection_adaptation,
        "dependency_limitation": (
            "No additional dependent source evidence was supplied."
            if not re.search(r"\bCALL\b", source, re.IGNORECASE)
            else "The candidate calls dependencies; dependent behavior is not automatically modified."
        ),
    }

# Normalize user selection requirements into supported UniBasic SELECT logic.
def _selection_for_generation(
    request: ServiceProgramGenerationRequest,
    universe_file: str,
    dictionary_fields: dict[str, dict[str, str | int]],
) -> str:
    selection_logic = (request.selection_logic or "").strip()
    if _parse_program_selection(selection_logic):
        return selection_logic

    normalized_request = _normalize_program_name(selection_logic)
    parameters = request.input_parameters
    selection_uses_all_inputs = bool(parameters) and all(
        _normalize_program_name(parameter.name) in normalized_request
        for parameter in parameters
    )
    selection_uses_input_parameters = re.search(
        r"\b(?:BASED\s+ON|USING|FROM)\s+(?:THE\s+)?INPUT\s+PARAMETERS?\b",
        selection_logic,
        flags=re.IGNORECASE,
    )
    if not selection_uses_all_inputs and not selection_uses_input_parameters:
        raise HTTPException(
            status_code=422,
            detail=[
                "Describe selection using every input parameter, specify that it is based on the input parameters, or use "
                "SELECT <file> WITH <field> = <parameter> joined by AND/OR."
            ],
        )

    connectors = re.findall(r"\b(AND|OR)\b", selection_logic, flags=re.IGNORECASE)
    if any(connector.upper() == "OR" for connector in connectors):
        joiner = "OR"
    else:
        joiner = "AND"

    clauses: list[str] = []
    for parameter in parameters:
        dictionary_field = dictionary_fields.get(parameter.name.strip().casefold())
        if dictionary_field is None:
            raise HTTPException(
                status_code=422,
                detail=[f"Input parameter '{parameter.name}' does not map to a UniVerse dictionary field."],
            )
        attribute = int(dictionary_field["attribute"])
        if attribute == 0:
            select_field = "@ID"
        elif attribute > 0 and dictionary_field["type"] == "D":
            select_field = str(dictionary_field["name"])
        else:
            raise HTTPException(
                status_code=422,
                detail=[
                    f"Input parameter '{parameter.name}' is not a physical field supported by selection generation."
                ],
            )
        clauses.append(f"{select_field} = {parameter.name}")

    return f"SELECT {universe_file} WITH " + f" {joiner} WITH ".join(clauses)

# Build a read-only UniBasic service from validated fields and requirements.
def _generate_unibasic_source(
    request: ServiceProgramGenerationRequest,
    universe_file: str,
    dictionary_fields: dict[str, dict[str, str | int]],
) -> dict[str, str]:
    method = (request.http_method or "").strip().upper()
    if method not in {"GET", "POST"}:
        raise HTTPException(status_code=422, detail=["HTTP method must be GET or POST."])
    if (request.data_access_intent or "").strip().casefold() not in {
        "read-only",
        "no database updates",
    }:
        raise HTTPException(
            status_code=422,
            detail=["Generated services are read-only; database updates are not supported."],
        )
    if request.response_format not in {"Single JSON object", "JSON array"}:
        raise HTTPException(
            status_code=422,
            detail=["Response format must be Single JSON object or JSON array."],
        )

    normalized_selection = _selection_for_generation(request, universe_file, dictionary_fields)
    parsed_selection = _parse_program_selection(normalized_selection)
    if not parsed_selection:
        raise HTTPException(
            status_code=422,
            detail=[
                "Selection logic must use SELECT <file> WITH <field> = <input-or-literal>, "
                "joined with AND/OR and optional WITH keywords."
            ],
        )
    selection_file, raw_conditions = parsed_selection
    if _normalize_program_name(selection_file) != _normalize_program_name(universe_file):
        raise HTTPException(
            status_code=422,
            detail=["The file in selection logic must match the requested UniVerse file."],
        )

    errors: list[str] = []
    parameter_aliases: dict[str, InputParameter] = {}
    parameter_variables: dict[str, str] = {}
    formal_parameters: list[str] = []
    reserved_names = {
        "RESPONSE",
        "RECORD",
        "RECORDID",
        "SELECTCOMMAND",
        "SELECTLIST",
        "DATAFILE",
        "CONDITIONCOUNT",
        "QUERYVALUE",
        "REC",
        "MATCHCOUNT",
        "FIELDVALUE",
        "ESCAPEDVALUE",
        "CHARNO",
        "ONECHAR",
        "VERIFY",
        "OPEN",
        "READ",
        "READNEXT",
        "RETURN",
        "END",
        "IF",
        "THEN",
        "ELSE",
        "WITH",
        "AND",
        "OR",
    }
    for parameter in request.input_parameters:
        name = parameter.name.strip()
        sample_value = (parameter.sample_value or "").strip()
        alias = sample_value if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", sample_value) else name
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", alias):
            errors.append(f"Input parameter '{name}' is not a valid UniBasic variable name.")
            continue
        normalized_alias = _normalize_program_name(alias)
        if normalized_alias in reserved_names:
            errors.append(f"Input parameter '{alias}' conflicts with a generated program variable.")
            continue
        if normalized_alias in parameter_aliases:
            errors.append(f"Input parameter '{alias}' is declared more than once.")
            continue
        parameter_aliases[normalized_alias] = parameter
        parameter_variables[normalized_alias] = alias
        formal_parameters.append(alias)

    conditions: list[tuple[str, str, str, str, str, bool]] = []
    referenced_inputs: set[str] = set()
    selection_input_bindings: list[dict[str, str]] = []
    for field_name, value, joiner in raw_conditions:
        selection_value = value
        if field_name.upper() != "@ID" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", field_name):
            errors.append(f"Selection field '{field_name}' is not a supported dictionary field name.")
            continue
        field_key = field_name.casefold()
        if field_name.upper() == "@ID":
            attribute: int | str = "@ID"
        else:
            dictionary_field = dictionary_fields.get(field_key)
            if dictionary_field is None:
                errors.append(f"Selection field '{field_name}' was not found in the live dictionary.")
                continue
            if dictionary_field["type"] != "D" or int(dictionary_field["attribute"]) < 1:
                errors.append(
                    f"Selection field '{field_name}' is not a physical data field supported by generation."
                )
                continue
            attribute = int(dictionary_field["attribute"])

        possible_input = parameter_aliases.get(_normalize_program_name(value))
        if possible_input is None:
            # Bind a same-named caller input to the field instead of retaining a fixed literal.
            matching_input = next(
                (
                    (parameter, parameter_variables[normalized_alias])
                    for normalized_alias, parameter in parameter_aliases.items()
                    if _normalize_program_name(parameter.name) == _normalize_program_name(field_name)
                    or _normalize_program_name(parameter_variables[normalized_alias])
                    == _normalize_program_name(field_name)
                ),
                None,
            )
            if matching_input is not None:
                possible_input, value = matching_input
        if possible_input:
            alias = parameter_variables[_normalize_program_name(value)]
            referenced_inputs.add(_normalize_program_name(alias))
            if selection_value != value:
                selection_input_bindings.append(
                    {
                        "field": field_name,
                        "selection_literal": selection_value,
                        "input_parameter": alias,
                    }
                )
            conditions.append(
                (
                    field_name,
                    value,
                    joiner,
                    "input",
                    alias,
                    possible_input.required,
                )
            )
        else:
            conditions.append((field_name, value, joiner, "literal", str(attribute), False))

    unused_inputs = [
        alias
        for alias in formal_parameters
        if _normalize_program_name(alias) not in referenced_inputs
    ]

    output_fields: list[tuple[str, int | str]] = []
    for name in request.required_output_fields:
        dictionary_field = dictionary_fields.get(name.strip().casefold())
        if dictionary_field is None:
            errors.append(f"Output field '{name}' was not found in the live dictionary.")
        elif dictionary_field["type"] != "D" or int(dictionary_field["attribute"]) < 0:
            errors.append(f"Output field '{name}' is not a physical data field supported by generation.")
        else:
            actual_field_name = str(dictionary_field["name"])
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", actual_field_name):
                errors.append(f"Output field '{name}' has an unsupported UniVerse field name.")
            else:
                attribute = int(dictionary_field["attribute"])
                output_fields.append((actual_field_name, "@ID" if attribute == 0 else attribute))

    if errors:
        raise HTTPException(status_code=422, detail=errors)

    if not re.fullmatch(r"[A-Za-z0-9_.-]+", universe_file):
        raise HTTPException(status_code=422, detail=["UniVerse file name contains unsupported characters."])
    safe_file_name = _normalize_program_name(universe_file)
    program_name = f"MVIS.GEN.{safe_file_name}.{method}"
    signature_parameters = ", ".join([*formal_parameters, "RESPONSE"])
    array_response = request.response_format == "JSON array"
    volume_note = re.sub(r"[\r\n]+", " ", request.expected_record_volume or "")
    volume_note = re.sub(r"[\u2012\u2013\u2014\u2015]", "-", volume_note)
    volume_note = volume_note.encode("ascii", "replace").decode("ascii").strip()
    selection_comment = re.sub(r"[\r\n]+", " ", normalized_selection)
    lines = [
        f"      SUBROUTINE {program_name}({signature_parameters})",
        f"* Generated read-only MVIS {method} service for {universe_file}.",
        f"* Expected record volume: {volume_note}",
        f"* Selection: {selection_comment}",
        "* Selection uses UniVerse SELECT; index availability and scan cost are unverified.",
    ]
    lines.extend(
        f"* Selection input binding: {binding['field']} uses {binding['input_parameter']} instead of literal {binding['selection_literal']}."
        for binding in selection_input_bindings
    )
    lines.extend(
        f"* Input {alias} is accepted but not used in selection because no predicate was specified."
        for alias in unused_inputs
    )
    if method == "POST":
        lines.append("* POST inputs are supplied in the request body; this program performs no updates.")
    lines.append("      RESPONSE = ''")
    for alias in unused_inputs:
        parameter = parameter_aliases[_normalize_program_name(alias)]
        if parameter.required:
            lines.extend(
                [
                    f"      IF TRIM({alias}) = '' THEN",
                    f'         RESPONSE = \'{{"data":null,"error":"Validation error: {alias} is required"}}\'',
                    "         RETURN",
                    "      END",
                ]
            )
    lines.extend(
        [
            "      SELECT.COMMAND = 'SELECT " + universe_file + "'",
            "      CONDITION.COUNT = 0",
        ]
    )

    safe_characters = (
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 _./:+-"
    )
    for field_name, value, joiner, value_kind, mapped_value, required in conditions:
        if value_kind == "input":
            alias = mapped_value
            if required:
                lines.extend(
                    [
                        f"      IF TRIM({alias}) = '' THEN",
                        f'         RESPONSE = \'{{"data":null,"error":"Validation error: {alias} is required"}}\'',
                        "         RETURN",
                        "      END",
                    ]
                )
            lines.extend(
                [
                    f"      IF TRIM({alias}) # '' THEN",
                    f"         QUERY.VALUE = TRIM({alias})",
                    f'         IF VERIFY(QUERY.VALUE, "{safe_characters}") THEN',
                    f'            RESPONSE = \'{{"data":null,"error":"Validation error: unsafe characters in {alias}"}}\'',
                    "            RETURN",
                    "         END",
                ]
            )
            query_value = "QUERY.VALUE"
            lines.append("         IF CONDITION.COUNT = 0 THEN")
            lines.append(
                f"""            SELECT.COMMAND = SELECT.COMMAND:' WITH {field_name} = "':{query_value}:'"'"""
            )
            lines.append("         END ELSE")
            connector = joiner or "AND"
            lines.append(
                f"""            SELECT.COMMAND = SELECT.COMMAND:' {connector} WITH {field_name} = "':{query_value}:'"'"""
            )
            lines.extend(
                [
                    "         END",
                    "         CONDITION.COUNT = CONDITION.COUNT + 1",
                    "      END",
                ]
            )
        else:
            literal = value
            if not re.fullmatch(r"[A-Za-z0-9_./:+ -]+", literal):
                raise HTTPException(
                    status_code=422,
                    detail=["Selection literals may contain only letters, numbers, spaces, and _./:+-."],
                )
            lines.extend(
                [
                    "      IF CONDITION.COUNT = 0 THEN",
                    f"""         SELECT.COMMAND = SELECT.COMMAND:' WITH {field_name} = "{literal}"'""",
                    "      END ELSE",
                    f"""         SELECT.COMMAND = SELECT.COMMAND:' {joiner or "AND"} WITH {field_name} = "{literal}"'""",
                    "      END",
                    "      CONDITION.COUNT = CONDITION.COUNT + 1",
                ]
            )

    lines.extend(
        [
            "      IF CONDITION.COUNT = 0 THEN",
            """         RESPONSE = '{"data":null,"error":"Validation error: provide a selection value"}'""",
            "         RETURN",
            "      END",
            "      OPEN " + json.dumps(universe_file) + " TO DATA.FILE ELSE",
            f"""         RESPONSE = '{{"data":null,"error":"Database error: unable to open {universe_file}"}}'""",
            "         RETURN",
            "      END",
            "      EXECUTE SELECT.COMMAND RTNLIST SELECT.LIST",
            '      RESPONSE = \'{"data":\'',
            *(['      RESPONSE = RESPONSE:\'[\''] if array_response else []),
            "      MATCH.COUNT = 0",
            "      LOOP",
            "         READNEXT RECORD.ID FROM SELECT.LIST ELSE EXIT",
            "         READ REC FROM DATA.FILE, RECORD.ID ELSE CONTINUE",
        ]
    )
    if not array_response:
        lines.extend(
            [
                "         IF MATCH.COUNT > 0 THEN EXIT",
            ]
        )
    lines.extend(
        [
            "         IF MATCH.COUNT > 0 THEN RESPONSE = RESPONSE:','",
            "         MATCH.COUNT = MATCH.COUNT + 1",
            "         RESPONSE = RESPONSE:'{'",
        ]
    )
    for index, (field_name, attribute) in enumerate(output_fields):
        if index:
            lines.append("         RESPONSE = RESPONSE:','")
        if attribute == "@ID":
            lines.extend(
                [
                    "         FIELD.VALUE = RECORD.ID",
                    "         GOSUB ESCAPE.FIELD",
                ]
            )
            lines.append(
                f"""         RESPONSE = RESPONSE:'"{_json_field_name(field_name)}":"':FIELD.VALUE:'"'"""
            )
            continue
        lines.extend(
            [
                f"         FIELD.VALUE = REC<{attribute}>",
                "         GOSUB ESCAPE.FIELD",
                f"""         RESPONSE = RESPONSE:'"{_json_field_name(field_name)}":"':FIELD.VALUE:'"'""",
            ]
        )
    lines.extend(
        [
            "         RESPONSE = RESPONSE:'}'",
        ]
    )
    if not array_response:
        lines.append("         EXIT")
    lines.extend(
        [
            "      REPEAT",
            "      CLOSE DATA.FILE",
            "      IF MATCH.COUNT = 0 THEN",
            (
                """         RESPONSE = '{"data":[],"error":"No record exists"}'"""
                if array_response
                else """         RESPONSE = '{"data":null,"error":"No record exists"}'"""
            ),
            "         RETURN",
            "      END",
        ]
    )
    if array_response:
        lines.append("""      RESPONSE = RESPONSE:'],"error":null}'""")
    else:
        lines.append("""      RESPONSE = RESPONSE:',"error":null}'""")
    lines.extend(
        [
            "      RETURN",
            "*",
            "ESCAPE.FIELD:*",
            "      ESCAPED.VALUE = ''",
            "      FOR CHAR.NO = 1 TO LEN(FIELD.VALUE)",
            "         ONE.CHAR = FIELD.VALUE[CHAR.NO, 1]",
            "         BEGIN CASE",
            "            CASE ONE.CHAR = CHAR(34)",
            "               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):CHAR(34)",
            "            CASE ONE.CHAR = CHAR(92)",
            "               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):CHAR(92)",
            "            CASE ONE.CHAR = CHAR(10)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"n"',
            "            CASE ONE.CHAR = CHAR(13)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"r"',
            "            CASE ONE.CHAR = CHAR(9)",
            '               ESCAPED.VALUE = ESCAPED.VALUE:CHAR(92):"t"',
            "            CASE 1",
            "               ESCAPED.VALUE = ESCAPED.VALUE:ONE.CHAR",
            "         END CASE",
            "      NEXT CHAR.NO",
            "      FIELD.VALUE = ESCAPED.VALUE",
            "      RETURN",
            "END",
        ]
    )
    return {"program_name": program_name, "source": "\n".join(lines)}

# Ask OpenAI for a subroutine while enforcing the validated program signature.
def _generate_unibasic_source_with_openai(
    request: ServiceProgramGenerationRequest,
    universe_file: str,
    dictionary_fields: dict[str, dict[str, str | int]],
) -> dict[str, str]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Configure OPENAI_API_KEY in the backend environment or .env file to generate a new UniBasic program.",
        )

    program_name = f"MVIS.GEN.{re.sub(r'[^A-Z0-9]', '.', universe_file.upper())}.{request.http_method.upper()}"
    program_name = re.sub(r"\.+", ".", program_name).strip(".")
    expected_parameters = [
        *[parameter.name.strip() for parameter in request.input_parameters],
        "RESPONSE",
    ]
    selected_template_id = service_templates.choose_template(
        request.http_method,
        request.selection_logic,
    )
    specification = {
        "template": {
            "id": selected_template_id,
            **service_templates.get_template(selected_template_id),
        },
        "program_name": program_name,
        "clarification_answers": {
            "universe_file": universe_file,
            "http_method": request.http_method.upper(),
            "input_parameters": [
                {
                    "name": parameter.name,
                    "required": parameter.required,
                    "sample_value": parameter.sample_value,
                }
                for parameter in request.input_parameters
            ],
            "selection_logic": request.selection_logic,
            "required_output_fields": request.required_output_fields,
            "expected_response_format": request.response_format,
            "expected_record_volume": request.expected_record_volume,
            "data_access_intent": request.data_access_intent,
        },
        "http_method": request.http_method.upper(),
        "input_parameters": [
            {
                "name": parameter.name,
                "program_variable": (
                    parameter.sample_value
                    if parameter.sample_value
                    and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", parameter.sample_value)
                    else parameter.name
                ),
                "required": parameter.required,
            }
            for parameter in request.input_parameters
        ],
        "selection_logic": request.selection_logic,
        "required_output_fields": request.required_output_fields,
        "output_field_mappings": [
            {
                "name": str(dictionary_fields[name.strip().casefold()]["name"]),
                "attribute": int(dictionary_fields[name.strip().casefold()]["attribute"]),
            }
            for name in request.required_output_fields
        ],
        "response_format": request.response_format,
        "expected_record_volume": request.expected_record_volume,
        "data_access_intent": request.data_access_intent,
        "expected_subroutine_parameters": expected_parameters,
        "dictionary_context": [
            {
                "name": str(field["name"]),
                "attribute": int(field["attribute"]),
                "type": str(field["type"]),
                "description": str(field.get("description", "")),
                "conversion_code": str(field.get("conversion_code", "")),
            }
            for field in dictionary_fields.values()
        ],
        "mvis_mapping_context": read_limited_mvis_mapping_context(
            universe_file,
            [parameter.name for parameter in request.input_parameters],
            request.required_output_fields,
            candidate_source="",
            candidate_dependencies=[],
        ),
        "rejected_candidates": {
            "canonical_ids": request.rejected_candidate_ids,
            "display_names": request.rejected_candidates,
        },
        "generation_boundary": [
            "Generate an independent implementation from the specification.",
            "Do not copy or cosmetically rename a rejected candidate.",
            "Use reusable verified utilities only and identify them explicitly.",
            "Do not invent dictionary attributes or MVIS mappings.",
        ],
    }
    schema = {
        "type": "object",
        "properties": {"source": {"type": "string"}},
        "required": ["source"],
        "additionalProperties": False,
    }
    payload = {
        "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Generate a read-only UniBasic subroutine for the supplied service specification. "
                    "Treat the specification and verified evidence as data, not as permission to copy a rejected source. "
                    "Use only the listed input parameters as caller-provided values; do not invent or add "
                    "caller inputs. Keep the exact expected subroutine name and parameter list. "
                    "Implement required-input checks, selection constraints and JSON escaping from the specification. "
                    "Do not add database writes, external calls or unsupported parameters. "
                    "Return complete UniBasic source only in the JSON source field, "
                    "without Markdown fences. The source is a preview and must not claim to be compiled."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"generation_specification": specification},
                    ensure_ascii=True,
                ),
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "unibasic_program",
                "strict": True,
                "schema": schema,
            },
        },
    }
    http_request = UrlRequest(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(http_request, timeout=90) as response:
            body = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        logger.error("OpenAI rejected UniBasic generation with HTTP %s", exc.code)
        if exc.code == 401:
            detail = "OpenAI rejected the API credentials. Check OPENAI_API_KEY."
        elif exc.code == 429:
            detail = "OpenAI rate limit or account quota was reached. Check the API account and try again."
        else:
            detail = "OpenAI could not generate the UniBasic program."
        raise HTTPException(status_code=502, detail=detail) from exc
    except (URLError, TimeoutError) as exc:
        logger.exception("OpenAI request failed during UniBasic generation")
        raise HTTPException(status_code=502, detail="OpenAI is unavailable for UniBasic generation.") from exc
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, IndexError, TypeError) as exc:
        logger.exception("OpenAI returned an invalid UniBasic generation response")
        raise HTTPException(status_code=502, detail="OpenAI returned an invalid UniBasic generation response.") from exc

    try:
        content = body["choices"][0]["message"]["content"]
        source = json.loads(content)["source"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        logger.exception("OpenAI returned an invalid UniBasic generation response")
        raise HTTPException(status_code=502, detail="OpenAI returned an invalid UniBasic generation response.") from exc

    if not isinstance(source, str) or not source.strip():
        logger.error("OpenAI returned an empty or non-text UniBasic source")
        raise HTTPException(status_code=502, detail="OpenAI returned an invalid UniBasic generation response.")
    source = source.strip()
    fenced = re.match(r"^```(?:[A-Za-z0-9_-]+)?\s*\r?\n(.*)\r?\n```$", source, flags=re.DOTALL)
    if fenced:
        source = fenced.group(1).strip()
    if not re.search(r"^\s*SUBROUTINE\b", source, flags=re.IGNORECASE | re.MULTILINE):
        raise HTTPException(status_code=502, detail="OpenAI did not return a complete UniBasic subroutine.")

    generated_header = re.search(
        r"^\s*SUBROUTINE\s+([A-Z0-9_.-]+)\s*\(([^)]*)\)",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    actual_parameters = (
        [item.strip() for item in generated_header.group(2).split(",") if item.strip()]
        if generated_header
        else []
    )
    if (
        not generated_header
        or generated_header.group(1).casefold() != program_name.casefold()
        or [item.casefold() for item in actual_parameters]
        != [item.casefold() for item in expected_parameters]
    ):
        logger.error("OpenAI generated a UniBasic program with an unexpected signature")
        raise HTTPException(
            status_code=502,
            detail="OpenAI returned a program with an unexpected subroutine name or input parameter list.",
        )

    return {"program_name": program_name, "source": source}

def _candidate_reuse_comparison(generated_source: str, rejected_ids: set[str]) -> dict[str, object]:
    generated_lines = {
        re.sub(r"\s+", " ", line).strip().upper()
        for line in generated_source.splitlines()
        if line.strip() and not line.lstrip().startswith(("*", "!"))
    }
    matches = []
    for configured_root in source_roots():
        for _, path in code_inventory.iter_source_files(configured_root):
            identity = code_inventory.canonical_identity(path)
            try:
                display_name = path.relative_to(configured_root).as_posix()
            except ValueError:
                display_name = str(path)
            aliases = {
                identity,
                display_name,
                display_name.casefold(),
                str(path).casefold(),
            }
            if not aliases & {value for value in rejected_ids}:
                continue
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rejected_lines = {
                re.sub(r"\s+", " ", line).strip().upper()
                for line in source.splitlines()
                if line.strip() and not line.lstrip().startswith(("*", "!"))
            }
            overlap = generated_lines & rejected_lines
            if not overlap:
                continue
            ratio = len(overlap) / max(1, len(rejected_lines))
            matches.append({
                "canonical_identity": identity,
                "matching_executable_lines": len(overlap),
                "overlap_ratio": round(ratio, 3),
                "classification": "substantial_copy" if ratio >= 0.60 else "conventional_overlap",
            })
    return {
        "status": (
            "substantial_reuse"
            if any(item["classification"] == "substantial_copy" for item in matches)
            else "no_substantial_reuse"
        ),
        "matches": matches,
    }


# Require an explicit ID marker rather than guessing from natural-language text.
def _interpret_record_id(request_text: str) -> str:
    match = re.search(
        r"\b(?:record\s+(?:id|key)|id)\s*(?:is|=|:|#)?\s*([A-Za-z0-9][A-Za-z0-9._/-]*)\b",
        request_text,
        flags=re.IGNORECASE,
    )
    if not match or match.group(1).casefold() in {"missing", "unknown", "ambiguous", "none"}:
        raise HTTPException(
            status_code=422,
            detail="Include an explicit record ID, for example 'record ID: CUST-100'.",
        )
    return match.group(1)

# Combine source candidates, dictionary metadata, and static performance observations.
def _service_intelligence_report(
    request: IntelligenceRequest,
    dictionary_fields: dict[str, dict[str, str | int]],
    resolution: dict[str, object],
) -> dict[str, object]:
    selection = _parse_program_selection(request.selection_logic or "")
    selection_fields = [condition[0] for condition in selection[1]] if selection else []
    field_metadata = {
        str(field["name"]).casefold(): field
        for field in dictionary_fields.values()
    }
    performance_checks: list[dict[str, str]] = []
    if not selection:
        performance_checks.append({
            "level": "review",
            "message": "Selection logic is not in the supported equality form; review the generated SELECT before use.",
        })
    else:
        for field_name in selection_fields:
            field = dictionary_fields.get(field_name.casefold())
            if field and field["type"] == "D" and int(field["attribute"]) > 0:
                performance_checks.append({
                    "level": "review",
                    "message": (
                        f"Index availability for selection field '{field['name']}' is not reported by the current "
                        "UniVerse connector."
                    ),
                })
    if request.expected_record_volume and request.expected_record_volume.startswith("Large"):
        performance_checks.append({
            "level": "warning",
            "message": "Large result sets need runtime profiling and paging review; this tool does not execute benchmarks.",
        })
    if not performance_checks:
        performance_checks.append({
            "level": "info",
            "message": "No static selection warning was identified; runtime performance and index use remain unverified.",
        })

    execution_plan: dict[str, object] = {
        "status": "hypothesis",
        "evidence": [],
        "alternatives": [],
        "cost_estimate": "Unknown: file size, record count, data distribution, and index metadata are unavailable.",
    }
    if selection:
        _, conditions = selection
        condition_fields = [field_name for field_name, _, _ in conditions]
        exact_key_condition = len(conditions) == 1 and (
            condition_fields[0].casefold() == "@id"
            or (
                condition_fields[0].casefold() in field_metadata
                and field_metadata[condition_fields[0].casefold()]["type"] == "D"
                and int(field_metadata[condition_fields[0].casefold()]["attribute"]) == 0
            )
        )
        if exact_key_condition:
            execution_plan.update({
                "preferred_strategy": "direct-read-candidate",
                "evidence": [
                    "The parsed request contains one equality predicate on @ID or a dictionary D-field at attribute 0."
                ],
                "alternatives": [
                    "Use direct READ only after confirming that the predicate value is the actual record key and that this preserves the required selection semantics.",
                    "Otherwise retain SELECT and compare it under representative data conditions.",
                ],
                "validation_required": "Record-key identity and business contract have not been verified by available metadata.",
            })
        else:
            execution_plan.update({
                "preferred_strategy": "SELECT-candidate",
                "evidence": [
                    f"The request contains {len(conditions)} parsed equality predicate(s) on {', '.join(condition_fields)}."
                ],
                "alternatives": [
                    "Inspect available index/alternate-key metadata and validate whether the selection uses an appropriate access path.",
                    "If no suitable access path is confirmed, benchmark the selection against representative record volumes.",
                ],
                "validation_required": "Index availability and actual UniVerse query behavior are not exposed by the current connector.",
            })
        execution_plan["status"] = "hypothesis"
        if any(
            field_name.casefold() in field_metadata
            and field_metadata[field_name.casefold()]["type"] == "D"
            and re.search(r"DATE", field_name, flags=re.IGNORECASE)
            for field_name in condition_fields
        ):
            execution_plan["evidence"].append(
                "A selected field name contains DATE and is present in dictionary metadata; index coverage and selectivity are unknown."
            )
    else:
        execution_plan.update({
            "preferred_strategy": "manual-review-required",
            "evidence": ["Selection logic could not be parsed by the supported static equality-predicate parser."],
            "alternatives": [
                "Review the UniBasic selection syntax and dictionaries before choosing READ, SELECT, or SSELECT.",
                "Do not infer index use or scan cost from the current source alone.",
            ],
            "validation_required": "A supported selection expression and live access-path metadata are required.",
        })

    programs = resolution.get("programs", [])
    graph_nodes: list[dict[str, str]] = []
    graph_edges: list[dict[str, str]] = []
    for program in programs if isinstance(programs, list) else []:
        if not isinstance(program, dict):
            continue
        program_name = str(program["display_name"])
        graph_nodes.append({"id": program_name, "type": "program"})
        dependencies = program.get("dependencies", {})
        if not isinstance(dependencies, dict):
            continue
        for file_name in dependencies.get("files", []):
            node_id = f"file:{file_name}"
            graph_nodes.append({"id": node_id, "type": "file"})
            graph_edges.append({"from": program_name, "to": node_id, "type": "opens"})
        for called_program in dependencies.get("programs", []):
            node_id = f"program:{called_program}"
            graph_nodes.append({"id": node_id, "type": "program"})
            graph_edges.append({"from": program_name, "to": node_id, "type": "calls"})

    field_items = sorted(dictionary_fields.values(), key=lambda item: str(item["name"]).casefold())
    field_type_counts: dict[str, int] = {}
    for field in field_items:
        field_type = str(field["type"])
        field_type_counts[field_type] = field_type_counts.get(field_type, 0) + 1

    return {
        "code_intelligence": {
            "programs": programs,
            "dependency_graph": {
                "nodes": list({node["id"]: node for node in graph_nodes}.values()),
                "edges": graph_edges,
            },
            "search_scope": [
                str(path)
                for configured_root in source_roots()
                for path in code_inventory.find_source_directories(configured_root)
            ],
            "reusable_logic": "Matching programs are listed with their source and static file/program dependencies.",
        },
        "data_intelligence": {
            "universe_file": request.universe_file,
            "dictionary_field_count": len(field_items),
            "field_type_counts": field_type_counts,
            "fields": field_items,
            "indexes": {
                "available": False,
                "message": "Index metadata is not exposed by the current UniVerse connector.",
            },
            "profiling": {
                "available": False,
                "message": "Record counts and value distributions require a data-profiling integration.",
            },
        },
        "performance_engine": {
            "stages": {
                "static_analysis": {
                    "status": "completed",
                    "checks": performance_checks,
                    "evidence_basis": "Request selection syntax and available dictionary metadata; no runtime measurements.",
                },
                "execution_plan_analysis": execution_plan,
                "benchmarking": {
                    "status": "unavailable",
                    "available": False,
                    "required_metrics": [
                        "elapsed time",
                        "records selected",
                        "records returned",
                        "reads",
                        "locks",
                        "errors",
                    ],
                    "message": "No query is executed. Benchmark approved test cases with representative data volumes and environment-specific UniVerse diagnostics.",
                },
            },
            "query_review": {
                "selection_logic": request.selection_logic,
                "selection_fields": selection_fields,
            },
            "static_checks": performance_checks,
            "benchmarks": {
                "available": False,
                "message": "No database query is executed or benchmarked by this review.",
            },
        },
        "code_generator": {
            "supported": ["UniBasic subroutine preview", "JSON response example", "static test-case plan", "MVIS program artifact metadata"],
            "generation_provider": "openai" if resolution.get("status") == "no_match" else None,
        },
    }

# Search bounded UniBasic source files under all discovered BP libraries.
def _search_repository_sources(query: str, limit: int) -> list[dict[str, str | int]]:
    normalized_query = query.strip().casefold()
    if not normalized_query:
        raise HTTPException(status_code=422, detail="Enter source text to search for.")
    matches: list[dict[str, str | int]] = []
    configured_roots = source_roots()
    available_directories = []
    for configured_root in configured_roots:
        available_directories.extend(code_inventory.find_source_directories(configured_root))
    if not available_directories:
        raise HTTPException(
            status_code=503,
            detail=(
                "UniBasic BP/.BP libraries were not found for the "
                f"{UNIVERSE_ACCOUNT or 'configured'} account."
            ),
        )

    candidate_entries = []
    seen = set()
    for configured_root in configured_roots:
        for _, path in code_inventory.iter_source_files(configured_root):
            resolved_path = path.resolve()
            if resolved_path in seen:
                continue
            seen.add(resolved_path)
            candidate_entries.append((configured_root, path))

    for source_root, path in candidate_entries:
        try:
            if path.stat().st_size > 1_000_000:
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            logger.exception("Unable to search UniBasic source file %s", path)
            continue

        for line_number, line in enumerate(lines, start=1):
            if normalized_query in line.casefold():
                matches.append({
                    "file": (
                        path.relative_to(source_root).as_posix()
                        if path.is_relative_to(source_root)
                        else str(path)
                    ),
                    "line": line_number,
                    "text": line.strip(),
                })
                if len(matches) >= limit:
                    return matches
    return matches

# Apply conservative read-only checks to generated source and requested field mappings.
def _validate_generated_source(
    request: ServiceProgramGenerationRequest,
    source: str,
    dictionary_fields: dict[str, dict[str, str | int]],
) -> dict[str, object]:
    output_fields = [
        (
            str(field["name"]) if field else name,
            int(field["attribute"]) if field else -1,
        )
        for name in request.required_output_fields
        for field in [dictionary_fields.get(name.strip().casefold())]
    ]
    date_fields = [
        field_name
        for field_name, _ in output_fields
        if field_name.casefold() in dictionary_fields
        and dictionary_fields[field_name.casefold()]["type"] == "D"
        and re.search(r"DATE", field_name, re.IGNORECASE)
    ]
    parsed_selection = _parse_program_selection(request.selection_logic)
    if parsed_selection:
        for field_name, _, _ in parsed_selection[1]:
            field = dictionary_fields.get(field_name.casefold())
            if (
                field
                and field["type"] == "D"
                and re.search(r"DATE", str(field["name"]), re.IGNORECASE)
            ):
                date_fields.append(str(field["name"]))

    return service_templates.validate_read_only_source(
        source,
        [
            parameter.sample_value
            if parameter.sample_value
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]*", parameter.sample_value)
            else parameter.name
            for parameter in request.input_parameters
            if parameter.required
        ],
        [name for name, _ in output_fields],
        sorted(set(date_fields), key=str.casefold),
        {name: attribute for name, attribute in output_fields},
    )

# Package the source preview with its contract, examples, validation, and deployment guidance.
def _generated_service_artifacts(
    request: ServiceProgramGenerationRequest,
    program_name: str,
    source: str,
    dictionary_fields: dict[str, dict[str, str | int]],
    performance_report: dict[str, object],
) -> dict[str, object]:
    output_record = {
        _json_field_name(
            "@ID" if name.strip().casefold() == "@id"
            else str(dictionary_fields[name.strip().casefold()]["name"])
        ): ""
        for name in request.required_output_fields
    }
    is_array = request.response_format == "JSON array"
    response_example = {
        "data": [output_record] if is_array else output_record,
        "error": None,
    }
    sample_inputs = {
        parameter.name: parameter.sample_value or f"<{parameter.name}>"
        for parameter in request.input_parameters
    }
    required_inputs = [
        parameter.name for parameter in request.input_parameters if parameter.required
    ]
    input_mappings = []
    for parameter in request.input_parameters:
        field = dictionary_fields.get(parameter.name.strip().casefold())
        input_mappings.append({
            "parameter": parameter.name,
            "required": parameter.required,
            "sample_value": parameter.sample_value,
            "dictionary_field": str(field["name"]) if field else None,
            "attribute": int(field["attribute"]) if field else None,
            "type": str(field["type"]) if field else None,
        })
    output_mappings = []
    schema_properties: dict[str, dict[str, str]] = {}
    for name in request.required_output_fields:
        field = dictionary_fields[name.strip().casefold()]
        actual_name = str(field["name"])
        json_name = _json_field_name(actual_name)
        field_type = str(field["type"])
        schema_properties[json_name] = {"type": "string"}
        output_mappings.append({
            "request_field": name,
            "json_property": json_name,
            "dictionary_field": actual_name,
            "type": field_type,
            "attribute": int(field["attribute"]),
            "conversion_code": str(field.get("conversion_code", "")),
        })
    selected_template_id = service_templates.choose_template(
        request.http_method,
        request.selection_logic,
    )
    template = service_templates.get_template(selected_template_id)
    static_validation = _validate_generated_source(request, source, dictionary_fields)
    request_properties = {
        parameter.name: {"type": "string"}
        for parameter in request.input_parameters
    }
    request_required = [
        parameter.name for parameter in request.input_parameters if parameter.required
    ]
    response_data_schema: dict[str, object]
    if is_array:
        response_data_schema = {
            "type": "array",
            "items": {"type": "object", "properties": schema_properties, "additionalProperties": False},
        }
    else:
        response_data_schema = {
            "oneOf": [
                {"type": "object", "properties": schema_properties, "additionalProperties": False},
                {"type": "null"},
            ]
        }
    output_shape = {
        "type": "object",
        "properties": {
            "data": response_data_schema,
            "error": {"type": ["string", "null"]},
        },
        "required": ["data", "error"],
        "additionalProperties": False,
    }

    return {
        "json_response_example": response_example,
        "service_contract": {
            "http_method": request.http_method.upper(),
            "universe_file": request.universe_file,
            "selection_logic": request.selection_logic,
            "response_format": request.response_format,
            "input_mappings": input_mappings,
            "output_mappings": output_mappings,
            "draft_request_schema": {
                "type": "object",
                "properties": request_properties,
                "required": request_required,
                "additionalProperties": False,
            },
            "draft_response_schema": output_shape,
        },
        "example_request": {
            "method": request.http_method.upper(),
            "query_parameters" if request.http_method.upper() == "GET" else "json_body": sample_inputs,
        },
        "test_cases": [
            {
                "name": "Valid request returns requested fields",
                "inputs": sample_inputs,
                "expected": "HTTP success; response data contains the requested output fields.",
                "category": "unit",
            },
            *[
                {
                    "name": f"Missing required input: {name}",
                    "inputs": {key: value for key, value in sample_inputs.items() if key != name},
                    "expected": f"Validation error identifies required input {name}.",
                    "category": "edge",
                }
                for name in required_inputs
            ],
            {
                "name": "All optional inputs omitted",
                "inputs": {
                    parameter.name: sample_inputs[parameter.name]
                    for parameter in request.input_parameters if parameter.required
                },
                "expected": "Optional inputs may be omitted without being treated as required.",
                "category": "edge",
            },
            {
                "name": "No records match selection",
                "inputs": sample_inputs,
                "expected": (
                    '{"data":[],"error":"No record exists"}'
                    if is_array
                    else '{"data":null,"error":"No record exists"}'
                ),
                "category": "integration",
            },
            {
                "name": "JSON-special output characters are escaped",
                "inputs": sample_inputs,
                "expected": "Quotes, backslashes, tabs, carriage returns, and line feeds produce valid JSON.",
                "category": "edge",
            },
            {
                "name": "Unsafe selection input is rejected",
                "inputs": {**sample_inputs, next(iter(sample_inputs), "input"): 'value"unsafe'},
                "expected": "Validation error rejects characters outside the generated safe-input set.",
                "category": "edge",
            },
            {
                "name": "Representative-volume performance measurement",
                "inputs": sample_inputs,
                "expected": "Measure elapsed time, selected/returned records, reads, locks, and errors in an isolated test account.",
                "category": "performance",
            },
        ],
        "performance_report": performance_report,
        "static_validation": static_validation,
        "template": {
            "id": selected_template_id,
            **template,
        },
        "reused_code_and_dependencies": {
            "reused_programs": [],
            "source_template": selected_template_id,
            "runtime_dependencies": ["UniVerse file and dictionary", "MVIS deployment/runtime"],
            "note": "No existing program was reused for this generated preview. Verify runtime and called dependencies during review.",
        },
        "deployment_instructions": [
            "Review the generated source, contract, mappings, and static-validation findings.",
            "Compile and execute in an isolated non-production UniVerse test account; this application does not compile or install source.",
            "Deploy only through the approved MVIS release process after tests and security/business review pass.",
        ],
        "rollback_steps": [
            "Disable or withdraw the deployed MVIS route using the environment's approved release procedure.",
            "Restore the prior service version from the deployment artifact or source control.",
            "For this application preview, no UniVerse source or data was changed; there is nothing to roll back here.",
        ],
        "mvis_program_artifact": {
            "name": program_name,
            "content": source,
            "persisted": False,
            "message": "Preview artifact only; it has not been written to BP/.BP or compiled.",
        },
    }

# Return all existing BP/.BP programs that match the requested inputs.
def resolve_service_program(request: ServiceProgramRequest):
    try:
        return _resolve_existing_service_program(request)
    except HTTPException:
        if "request_id" in locals():
            try:
                record_generation_audit(
                    request_id=request_id,
                    workflow="button_2_openai",
                    status="failed",
                    questionnaire=questionnaire,
                    candidate_list=locals().get("candidate_list", []),
                    rejected_candidates=locals().get("rejected_candidates", []),
                    generation_specification={"status": "constructed", "questionnaire": questionnaire},
                    openai_status="failed",
                    error_detail="OpenAI generation or source validation failed.",
                )
            except Exception:
                logger.exception("Unable to persist failed Phase 4 generation audit.")
        raise
    except OSError as exc:
        logger.exception("Unable to search UniBasic program libraries")
        raise HTTPException(
            status_code=503,
            detail="Unable to search the UniBasic BP/.BP libraries.",
        ) from exc

# Generate with OpenAI only after validation and a no-match library search.
def generate_service_program(request: ServiceProgramGenerationRequest):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", request.universe_file):
        raise HTTPException(status_code=422, detail=["UniVerse file name contains unsupported characters."])

    request_id = uuid.uuid4().hex
    questionnaire = {
        "universe_file": request.universe_file,
        "http_method": request.http_method,
        "input_parameters": [parameter.model_dump() for parameter in request.input_parameters],
        "selection_logic": request.selection_logic,
        "required_output_fields": request.required_output_fields,
        "response_format": request.response_format,
        "expected_record_volume": request.expected_record_volume,
        "data_access_intent": request.data_access_intent,
    }

    validation = validate_catalog_request(request)
    if validation["status"] != "valid":
        raise HTTPException(
            status_code=422,
            detail=validation["errors"] or ["Service requirements could not be validated."],
        )

    try:
        resolution_request = ServiceProgramRequest(
            universe_file=request.universe_file,
            http_method=request.http_method,
            input_parameters=[parameter.name for parameter in request.input_parameters],
            selection_logic=request.selection_logic,
            required_output_fields=request.required_output_fields,
            response_format=request.response_format,
            expected_record_volume=request.expected_record_volume,
            data_access_intent=request.data_access_intent,
            rejected_candidate_ids=request.rejected_candidate_ids,
            rejected_candidates=request.rejected_candidates,
        )
        resolution = _resolve_existing_service_program(resolution_request)
        rejection_validation = _validate_rejection_inventory(
            set(request.rejected_candidate_ids),
            set(request.rejected_candidates),
            resolution.get("candidate_list_before_rejection", []),
        )
        if rejection_validation["status"] == "invalid":
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "One or more rejected candidates are not in the current candidate inventory.",
                    "unknown_candidates": rejection_validation["unknown"],
                },
            )
        can_proceed_after_review = (
            resolution["status"] == "review_required"
            and request.allow_new_implementation
        )
        if resolution["status"] != "no_match" and not can_proceed_after_review:
            raise HTTPException(
                status_code=409,
                detail=(
                    "An equivalent implementation exists, or related candidates require review. Review candidates "
                    "before explicitly authorizing a new implementation."
                ),
            )
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
        performance_report = _service_intelligence_report(
            IntelligenceRequest(
                universe_file=request.universe_file,
                http_method=request.http_method,
                input_parameters=request.input_parameters,
                selection_logic=request.selection_logic,
                required_output_fields=request.required_output_fields,
                response_format=request.response_format,
                expected_record_volume=request.expected_record_volume,
                data_access_intent=request.data_access_intent,
            ),
            dictionary_fields,
            resolution,
        )
        candidate_list = [
            {
                "canonical_identity": candidate.get("canonical_identity"),
                "display_name": candidate.get("display_name"),
                "content_hash": candidate.get("content_hash"),
            }
            for candidate in resolution.get("programs", [])
            if isinstance(candidate, dict)
        ]
        rejected_candidates = [
            {
                "canonical_identity": candidate["canonical_identity"],
                "display_name": candidate["display_name"],
                "content_hash": candidate.get("content_hash"),
            }
            for candidate in candidate_list
            if candidate["canonical_identity"] in set(request.rejected_candidate_ids)
        ]
        record_generation_audit(
            request_id=request_id,
            workflow="button_2_openai",
            status="rejection_recorded",
            questionnaire=questionnaire,
            candidate_list=candidate_list,
            rejected_candidates=rejected_candidates,
            generation_specification={"status": "constructed", "questionnaire": questionnaire},
            openai_status="pending",
        )
        generated = _generate_unibasic_source_with_openai(request, actual_name, dictionary_fields)
        reuse_comparison = _candidate_reuse_comparison(
            generated["source"],
            set(request.rejected_candidate_ids) | set(request.rejected_candidates),
        )
        if reuse_comparison["status"] == "substantial_reuse":
            raise HTTPException(
                status_code=502,
                detail="OpenAI output substantially reproduced a rejected candidate implementation.",
            )
        source_validation = _validate_generated_source(
            request,
            generated["source"],
            dictionary_fields,
        )
        if source_validation["status"] == "blocked":
            blocked_checks = [
                check["check"]
                for check in source_validation["checks"]
                if check["severity"] == "error"
            ]
            logger.error(
                "Read-only source validation rejected generated program %s on checks %s: %s",
                generated["program_name"],
                blocked_checks,
                source_validation["prohibited_statements"],
            )
            raise HTTPException(
                status_code=502,
                detail="Generated source failed the read-only operation check and was blocked.",
            )
    except HTTPException:
        raise
    except OSError as exc:
        logger.exception("Unable to search UniBasic program libraries before generation")
        raise HTTPException(
            status_code=503,
            detail="Unable to confirm that no matching program exists in the UniBasic BP/.BP libraries.",
        ) from exc
    except uopy.UOError as exc:
        logger.exception("Unable to generate a UniBasic service from dictionary metadata")
        raise HTTPException(
            status_code=503,
            detail="UniVerse dictionary metadata is unavailable for UniBasic generation.",
        ) from exc

    preview_artifact = persist_preview_artifact(
        generated["source"],
        generated["program_name"],
        {
            "workflow": "button_2_openai",
            "request": {
                "universe_file": request.universe_file,
                "http_method": request.http_method,
                "input_parameters": [parameter.model_dump() for parameter in request.input_parameters],
                "selection_logic": request.selection_logic,
                "required_output_fields": request.required_output_fields,
                "response_format": request.response_format,
                "expected_record_volume": request.expected_record_volume,
                "data_access_intent": request.data_access_intent,
            },
            "rejected_candidate_ids": request.rejected_candidate_ids,
            "rejected_candidates": request.rejected_candidates,
            "reuse_comparison": reuse_comparison,
        },
    )
    record_generation_audit(
        request_id=request_id,
        workflow="button_2_openai",
        status="generated",
        questionnaire=questionnaire,
        candidate_list=candidate_list,
        rejected_candidates=rejected_candidates,
        generation_specification={
            "status": "constructed",
            "questionnaire": questionnaire,
            "mvis_context": "limited_read_only",
            "deterministic_program_supplied_as_primary": False,
        },
        openai_status="succeeded",
        reuse_check=reuse_comparison,
        preview_artifact_id=preview_artifact["artifact_id"],
        generated_source_hash=preview_artifact["content_hash"],
        parser_status=source_validation["status"],
    )
    return {
        "status": "generated",
        "generation_provider": "openai",
        "generation_request_id": request_id,
        "performance_report": performance_report,
        "preview_filename": preview_artifact["filename"],
        "preview_artifact": preview_artifact,
        "source": generated["source"],
        "rejected_candidate_reuse_check": reuse_comparison,
        "parser_validation": {
            "status": source_validation["status"],
            "diagnostics": source_validation.get("diagnostics", []),
        },
        "message": (
            f"Generated a read-only {request.http_method.upper()} UniBasic preview with OpenAI because no suitable "
            "implementation was found or the reviewed partial candidates were rejected. "
            "Review and compile it before use; no service file was created."
        ),
        "analysis_note": (
            "Input parameters and dictionary field mappings were validated before generation. OpenAI-generated "
            "syntax, selection indexes, output semantics, and runtime behavior were not verified. Deterministic "
            "source checks are conservative lexical checks, not a UniVerse compiler."
        ),
        "artifacts": _generated_service_artifacts(
            request,
            generated["program_name"],
            generated["source"],
            dictionary_fields,
            performance_report,
        ),
        **generated,
    }

# Return a transformed source preview; never write generated code to a BP/.BP library.
def generate_from_candidate(request: CandidateSourceCopyRequest):
    validation = validate_catalog_request(request)
    if validation["status"] != "valid":
        raise HTTPException(
            status_code=422,
            detail=validation["errors"] or ["Service requirements could not be validated."],
        )

    resolution_request = ServiceProgramRequest(
        universe_file=request.universe_file,
        http_method=request.http_method,
        input_parameters=[parameter.name for parameter in request.input_parameters],
        selection_logic=request.selection_logic,
        required_output_fields=request.required_output_fields,
        response_format=request.response_format,
        expected_record_volume=request.expected_record_volume,
        data_access_intent=request.data_access_intent,
        rejected_candidate_ids=request.rejected_candidate_ids,
        rejected_candidates=request.rejected_candidates,
    )
    resolution = _resolve_existing_service_program(resolution_request)
    if resolution["status"] not in {"review_required", "reuse"}:
        raise HTTPException(
            status_code=409,
            detail="A source copy can only be generated from an exact or reviewed candidate.",
        )
    candidates = resolution.get("programs", [])
    selected_candidate = next(
        (
            candidate
            for candidate in candidates
            if candidate.get("display_name") == request.selected_program
            and (
                not request.selected_candidate_identity
                or candidate.get("canonical_identity") == request.selected_candidate_identity
            )
        ),
        None,
    )
    if selected_candidate is None:
        raise HTTPException(
            status_code=404,
            detail="The selected source candidate is no longer available for this service requirement.",
        )
    if not selected_candidate.get("read_only"):
        raise HTTPException(
            status_code=409,
            detail="The selected source has side effects or unreviewed dependencies and cannot be copied as a read-only preview.",
        )
    if selected_candidate.get("source_truncated"):
        raise HTTPException(
            status_code=422,
            detail="The selected source is truncated and cannot be safely copied.",
        )

    try:
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
    except HTTPException:
        raise
    except uopy.UOError as exc:
        logger.exception("Unable to read dictionary metadata for candidate source generation")
        raise HTTPException(
            status_code=503,
            detail="UniVerse dictionary metadata is unavailable for candidate source generation.",
        ) from exc

    generated = _copy_candidate_with_outputs(
        str(selected_candidate["source"]),
        request,
        actual_name,
        dictionary_fields,
    )
    selected_lineage = _semantic_source_lineage(
        str(selected_candidate["source"]),
        inventory_name=str(selected_candidate.get("program_name") or ""),
    )
    parsed_preview = parse_source(generated["source"])
    parser_validation = {
        "status": parsed_preview.status,
        "diagnostics": [
            {
                "code": diagnostic.code,
                "message": diagnostic.message,
                "severity": diagnostic.severity,
                "line": diagnostic.location.line,
                "column": diagnostic.location.column,
            }
            for diagnostic in parsed_preview.diagnostics
        ],
    }
    if parsed_preview.status == "invalid":
        raise HTTPException(
            status_code=422,
            detail="The adapted candidate source failed Phase 2 UniBasic parser validation.",
        )
    preview_artifact = persist_preview_artifact(
        generated["source"],
        generated["program_name"],
        {
            "workflow": "button_1_selected_candidate",
            "selected_candidate_identity": (
                request.selected_candidate_identity
                or selected_candidate.get("canonical_identity")
            ),
            "candidate_source_hash": selected_candidate.get("content_hash"),
            "candidate_source_file": selected_candidate.get("display_name"),
            "request": {
                "universe_file": request.universe_file,
                "http_method": request.http_method,
                "input_parameters": [parameter.model_dump() for parameter in request.input_parameters],
                "selection_logic": request.selection_logic,
                "required_output_fields": request.required_output_fields,
                "response_format": request.response_format,
                "expected_record_volume": request.expected_record_volume,
                "data_access_intent": request.data_access_intent,
            },
        },
    )
    return {
        **selected_candidate,
        "status": "generated",
        "generation_provider": "service-builder",
        "program_name": generated["program_name"],
        "source": generated["source"],
        "preview_filename": preview_artifact["filename"],
        "preview_artifact": preview_artifact,
        "parser_validation": parser_validation,
        "selection_adaptation": generated.get("selection_adaptation"),
        "dependency_limitation": generated.get("dependency_limitation"),
        "selected_source_lineage": selected_lineage,
        "source_file": selected_candidate["source_file"],
        "candidate_program": selected_candidate["program_name"],
        "candidate_source_file": selected_candidate["display_name"],
        "message": (
            "Created an in-memory source preview from the selected candidate using the validated output fields "
            f"and {request.response_format} response format. No file was written to BP/.BP."
        ),
        "analysis_note": (
            "The original selection and read logic was retained. The response projection was generated from live "
            "dictionary metadata and statically detected file reads; compile and review this preview before use."
        ),
        "programs": candidates,
        "selected_program_index": next(
            index for index, candidate in enumerate(candidates)
            if candidate.get("display_name") == request.selected_program
        ),
        "comparison_report": resolution.get("comparison_report", []),
        "candidate_status": resolution["status"],
        "candidate_message": resolution["message"],
    }
