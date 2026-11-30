import json
import logging

import uopy
from fastapi import HTTPException, Query

import inventory as code_inventory
import search_index
from api.core.config import ACCOUNT_ROOT, CATALOG_PATH, INVENTORY_PATH
from api.core.universe import read_dictionary_fields as _read_dictionary_fields
from api.core.universe import require_file as _require_file
from api.core.universe import universe_session
from api.models.intelligence import IntelligenceRequest, InventorySearchRequest, RepositorySearchRequest
from api.models.services import ServiceProgramRequest
from api.services.service_programs import (
    _resolve_existing_service_program,
    _search_repository_sources,
    _service_intelligence_report,
)

logger = logging.getLogger(__name__)

# Add dictionary metadata read from UniVerse for literal source file references.
def _enrich_inventory_dictionaries(inventory: dict[str, object]) -> list[str]:
    warnings: list[str] = []
    files = inventory.get("files", [])
    graph = inventory.get("dependency_graph", {})
    dictionary_by_file: dict[str, list[dict[str, str | int]]] = {}
    if not isinstance(files, list):
        return ["The inventory file catalog has an unsupported structure."]
    with universe_session() as session:
        for file_entry in files:
            if not isinstance(file_entry, dict):
                continue
            file_name = str(file_entry["name"])
            try:
                actual_name = _require_file(session, file_name)
                fields = _read_dictionary_fields(session, actual_name)
            except (HTTPException, uopy.UOError) as exc:
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                message = f"UniVerse dictionary unavailable for {file_name}: {reason}"
                logger.warning("%s", message)
                file_entry["dictionary_status"] = "unavailable"
                file_entry["dictionary_error"] = message
                warnings.append(message)
                continue
            file_entry["dictionary_status"] = "available"
            file_entry["dictionary_fields"] = sorted(
                fields.values(),
                key=lambda item: str(item["name"]).casefold(),
            )
            dictionary_by_file[file_name.casefold()] = list(fields.values())
            if isinstance(graph, dict):
                nodes = graph.setdefault("nodes", [])
                edges = graph.setdefault("edges", [])
                node_ids = {node["id"] for node in nodes if isinstance(node, dict) and "id" in node}
                file_id = f"file:{file_entry['name']}"
                for field in fields.values():
                    field_id = f"dictionary:{actual_name}:{field['name']}"
                    if field_id not in node_ids:
                        nodes.append({"id": field_id, "type": "dictionary_field"})
                        node_ids.add(field_id)
                    edges.append(
                        {
                            "from": file_id,
                            "to": field_id,
                            "type": "defines",
                        }
                    )
    programs = inventory.get("programs", [])
    if isinstance(programs, list):
        for program in programs:
            if not isinstance(program, dict):
                continue
            bindings = program.get("dependencies", {}).get("record_file_bindings", {})
            for reference in program.get("field_references", []):
                if not isinstance(reference, dict):
                    continue
                candidate_files = bindings.get(reference["record_variable"], [])
                reference["file_candidates"] = sorted(set(candidate_files), key=str.casefold)
                if len(reference["file_candidates"]) != 1:
                    reference["dictionary_resolution"] = "ambiguous" if candidate_files else "unresolved"
                    continue
                file_name = reference["file_candidates"][0]
                matches = [
                    field
                    for field in dictionary_by_file.get(file_name.casefold(), [])
                    if field["type"] == "D" and int(field["attribute"]) == int(reference["attribute"])
                ]
                matched_names = sorted({str(field["name"]) for field in matches}, key=str.casefold)
                reference["dictionary_field_candidates"] = matched_names
                if len(matched_names) == 1:
                    reference["dictionary_field"] = matched_names[0]
                    reference["dictionary_resolution"] = "resolved"
                    if isinstance(graph, dict):
                        graph.setdefault("edges", []).append(
                            {
                                "from": f"program:{program['name']}",
                                "to": f"dictionary:{file_name}:{matched_names[0]}",
                                "type": "references",
                            }
                        )
                else:
                    reference["dictionary_resolution"] = (
                        "ambiguous" if matched_names else "not_found_in_dictionary"
                    )
    return warnings

# Summarize repository matches, dictionary metadata, and static performance checks.
def analyze_service_intelligence(request: IntelligenceRequest):
    try:
        resolution_request = ServiceProgramRequest(
            universe_file=request.universe_file,
            http_method=request.http_method,
            input_parameters=[parameter.name for parameter in request.input_parameters],
            selection_logic=request.selection_logic,
            required_output_fields=request.required_output_fields,
            data_access_intent=request.data_access_intent,
        )
        try:
            resolution = _resolve_existing_service_program(resolution_request)
        except HTTPException:
            raise
        except OSError as exc:
            logger.exception("Unable to search UniBasic programs for output-specific source generation")
            raise HTTPException(
                status_code=503,
                detail="Unable to search the UniBasic BP/.BP libraries for the selected source.",
            ) from exc
        with universe_session() as session:
            actual_name = _require_file(session, request.universe_file)
            dictionary_fields = _read_dictionary_fields(session, actual_name)
        return _service_intelligence_report(request, dictionary_fields, resolution)
    except HTTPException:
        raise
    except OSError as exc:
        logger.exception("Unable to analyze the UniBasic repository")
        raise HTTPException(status_code=503, detail="Repository intelligence is unavailable.") from exc
    except uopy.UOError as exc:
        logger.exception("Unable to read UniVerse metadata for intelligence analysis")
        raise HTTPException(status_code=503, detail="Data intelligence is unavailable.") from exc

# Find matching source lines in the account's BP/.BP program libraries.
def search_repository(request: RepositorySearchRequest):
    try:
        matches = _search_repository_sources(request.query.strip(), request.limit)
        return {"query": request.query, "matches": matches, "match_count": len(matches)}
    except HTTPException:
        raise
    except OSError as exc:
        logger.exception("Unable to search UniBasic source libraries")
        raise HTTPException(status_code=503, detail="Repository source search is unavailable.") from exc

# Build and persist a source inventory enriched with live UniVerse dictionaries.
def ingest_code_inventory():
    try:
        inventory = code_inventory.build_inventory(
            ACCOUNT_ROOT,
            include_source_text=True,
        )
        warnings = _enrich_inventory_dictionaries(inventory)
        sqlite_catalog = search_index.ingest_inventory(inventory, CATALOG_PATH)
        for program in inventory["programs"]:
            program.pop("_source_text", None)
        code_inventory.write_inventory(inventory, INVENTORY_PATH)
        return {
            "status": "ingested",
            "inventory_path": str(INVENTORY_PATH),
            "program_count": inventory["program_count"],
            "file_count": inventory["file_count"],
            "skipped_source_count": len(inventory["skipped_sources"]),
            "warnings": warnings,
            "limitations": inventory["limitations"],
            "sqlite_catalog": sqlite_catalog,
        }
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OSError, ValueError, RuntimeError, uopy.UOError) as exc:
        logger.exception("Unable to ingest the UniBasic source inventory")
        raise HTTPException(status_code=503, detail="UniBasic source inventory ingestion failed.") from exc

# Return a paged view of the most recently persisted inventory.
def get_code_inventory(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    include_graph: bool = False,
):
    try:
        inventory = code_inventory.read_inventory(INVENTORY_PATH)
        programs = inventory.get("programs", [])
        files = inventory.get("files", [])
        graph = inventory.get("dependency_graph", {"nodes": [], "edges": []})
        return {
            "schema_version": inventory["schema_version"],
            "generated_at": inventory["generated_at"],
            "program_count": inventory["program_count"],
            "file_count": inventory["file_count"],
            "offset": offset,
            "limit": limit,
            "programs": programs[offset:offset + limit],
            "files": files[offset:offset + limit],
            "dependency_graph": graph if include_graph else {
                "node_count": len(graph.get("nodes", [])),
                "edge_count": len(graph.get("edges", [])),
                "available": False,
                "message": "Pass include_graph=true to retrieve dependency graph data.",
            },
            "limitations": inventory.get("limitations", []),
            "skipped_sources": inventory.get("skipped_sources", []),
        }
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="No inventory exists yet; run POST /intelligence/inventory/ingest first.",
        ) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.exception("Unable to read the UniBasic source inventory")
        raise HTTPException(status_code=503, detail="The persisted UniBasic inventory is unavailable or invalid.") from exc

# Combine exact source/entity search with lexical retrieval over parsed business metadata.
def search_code_inventory(request: InventorySearchRequest):
    if search_index.is_configured():
        try:
            if not search_index.catalog_exists(CATALOG_PATH):
                inventory = code_inventory.build_inventory(ACCOUNT_ROOT, include_source_text=True)
                search_index.ingest_inventory(inventory, CATALOG_PATH)
                for program in inventory["programs"]:
                    program.pop("_source_text", None)
                code_inventory.write_inventory(inventory, INVENTORY_PATH)
            exact_matches = (
                search_index.search_exact(request.query, request.limit, CATALOG_PATH)
                if request.mode in {"exact", "hybrid"}
                else []
            )
            semantic_result = (
                search_index.search_semantic(request.query, request.limit, CATALOG_PATH)
                if request.mode in {"semantic", "hybrid"}
                else {"matches": [], "method": "not requested"}
            )
        except (OSError, RuntimeError, ValueError) as exc:
            logger.exception("SQLite source search is unavailable")
            raise HTTPException(
                status_code=503,
                detail=f"SQLite source search is unavailable. Refresh the inventory and retry. Details: {exc}",
            ) from exc
        semantic_matches = semantic_result["matches"]
        semantic_method = semantic_result["method"]
        embeddings_enabled = False
        search_backend = "sqlite"
    else:
        try:
            inventory = code_inventory.read_inventory(INVENTORY_PATH)
        except FileNotFoundError:
            try:
                inventory = code_inventory.build_inventory(ACCOUNT_ROOT)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.exception("Unable to load the UniBasic inventory for search")
            raise HTTPException(
                status_code=503,
                detail="The persisted UniBasic inventory is unavailable or invalid.",
            ) from exc

        try:
            exact_matches = (
                (
                    _search_repository_sources(request.query, request.limit)
                    + code_inventory.search_exact_inventory(inventory, request.query, request.limit)
                )[:request.limit]
                if request.mode in {"exact", "hybrid"}
                else []
            )
        except HTTPException:
            raise
        except OSError as exc:
            logger.exception("Unable to run exact UniBasic source search")
            raise HTTPException(status_code=503, detail="Exact UniBasic source search is unavailable.") from exc
        semantic_matches = (
            code_inventory.search_inventory(inventory, request.query, "semantic", request.limit)
            if request.mode in {"semantic", "hybrid"}
            else []
        )
        semantic_method = "local lexical matching over identifiers, purpose comments, files, and extracted operations"
        embeddings_enabled = False
        search_backend = "local-json"
    return {
        "query": request.query,
        "mode": request.mode,
        "exact_matches": exact_matches,
        "semantic_matches": semantic_matches,
        "semantic_method": semantic_method,
        "embeddings_enabled": embeddings_enabled,
        "search_backend": search_backend,
    }
