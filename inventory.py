# Builds and searches the cached UniBasic inventory used to match requests to source programs and dictionary metadata.
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)
MAX_SOURCE_BYTES = 5_000_000
OUTPUT_PARAMETERS = {"RESPONSE", "RESPONSEDATA", "HTTPSTATUS", "ERRORMESSAGE", "REQUESTURL"}


# Discover the UniBasic BP/.BP libraries that contain the source inventory to analyze.
def find_source_directories(account_root: Path) -> list[Path]:
    # Discover BP libraries and any directory ending in .BP without following links.
    account_root = account_root.resolve()
    source_directories: list[Path] = []
    for current, directories, _ in os.walk(account_root, topdown=True, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(
            name
            for name in directories
            if not (current_path / name).is_symlink()
        )
        if current_path == account_root:
            continue
        directory_name = current_path.name.casefold()
        if directory_name == "bp" or directory_name.endswith(".bp"):
            source_directories.append(current_path)

    return sorted(
        source_directories,
        key=lambda path: path.relative_to(account_root).as_posix().casefold(),
    )


# Enumerate each source file once, grouped under the closest matching library root.
def iter_source_files(account_root: Path) -> list[tuple[Path, Path]]:
    """Return each source file once, attributed to its nearest matching library."""
    account_root = account_root.resolve()
    libraries = find_source_directories(account_root)
    libraries.sort(
        key=lambda path: (
            -len(path.relative_to(account_root).parts),
            path.relative_to(account_root).as_posix().casefold(),
        )
    )
    files_by_path: dict[str, tuple[Path, Path]] = {}
    for library in libraries:
        for path in library.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            key = str(path.resolve()).casefold()
            files_by_path.setdefault(key, (library, path))
    return sorted(
        files_by_path.values(),
        key=lambda item: item[1].relative_to(account_root).as_posix().casefold(),
    )


# Filter executable UniBasic lines while ignoring comment-only lines and blank rows.
def _source_lines(source: str) -> list[tuple[int, str]]:
    # Keep executable UniBasic lines while excluding full-line comments.
    return [
        (number, line.rstrip())
        for number, line in enumerate(source.splitlines(), start=1)
        if line.strip() and not line.lstrip().startswith(("*", "!"))
    ]


# Extract the declared routine name, routine type, and formal parameters from a UniBasic program header.
def _program_name(source: str, path: Path) -> tuple[str, str, list[str]]:
    # Extract program declaration, program type, and formal parameters.
    header = re.search(
        r"^\s*(SUBROUTINE|PROGRAM)\s+([A-Z0-9_. -]+?)(?:\s*\(([^)]*)\))?\s*$",
        source,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    if not header:
        return path.stem, "unknown", []
    parameters = [item.strip() for item in (header.group(3) or "").split(",") if item.strip()]
    return header.group(2).strip(), header.group(1).upper(), parameters


# Pull the leading source comment as a safe, conservative summary of program intent.
def _purpose(source: str, program_name: str) -> str:
    # Use the first meaningful source comment as a conservative purpose summary.
    for line in source.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith(("*", "!")):
            purpose = text[1:].strip()
            if purpose and not purpose.casefold().startswith(("generated", "selection uses")):
                return purpose[:300]
    return f"No purpose comment found for {program_name}."


# Inspect one source file to capture dependencies, read/write behavior, and service metadata.
def _analyze_program(source: str, path: Path, relative_path: str) -> dict[str, Any]:
    # Extract recognizable dependencies, data operations, business rules, and static risks.
    name, program_type, parameters = _program_name(source, path)
    lines = _source_lines(source)
    executable = "\n".join(line for _, line in lines)
    operations = {
        operation: [
            {"line": number, "statement": line.strip()[:300]}
            for number, line in lines
            if re.search(rf"\b{operation}\b(?![A-Z0-9_.])", line, flags=re.IGNORECASE)
        ]
        for operation in ("OPEN", "READU", "READ", "WRITE", "SELECT", "SSELECT", "DELETE")
    }
    calls = sorted(
        {
            match.group(1).strip("\"'")
            for match in re.finditer(
                r"\bCALL\s+(?:@?SUBROUTINE\s+)?@?([\"']?[A-Z][A-Z0-9_.-]*[\"']?)",
                executable,
                flags=re.IGNORECASE,
            )
        },
        key=str.casefold,
    )
    labels = {
        match.group(1).upper()
        for match in re.finditer(r"^\s*([A-Z][A-Z0-9_.-]*)\s*:\s*$", executable, flags=re.IGNORECASE | re.MULTILINE)
    }
    gosubs = sorted(
        {
            match.group(1).upper()
            for match in re.finditer(r"\bGOSUB\s+([A-Z][A-Z0-9_.-]*)", executable, flags=re.IGNORECASE)
        }
    )
    literal_files = sorted(
        {
            match.group(1).strip("\"'")
            for match in re.finditer(
                r"\bOPEN(?:\s+DICT)?\s+[\"']?([A-Z][A-Z0-9_.-]*)[\"']?\s+TO\b",
                executable,
                flags=re.IGNORECASE,
            )
        },
        key=str.casefold,
    )
    file_handles = {
        match.group(2).upper(): match.group(1).strip("\"'")
        for match in re.finditer(
            r"\bOPEN(?:\s+DICT)?\s+[\"']?([A-Z][A-Z0-9_.-]*)[\"']?\s+TO\s+([A-Z][A-Z0-9_.-]*)",
            executable,
            flags=re.IGNORECASE,
        )
    }
    record_file_bindings: dict[str, list[str]] = {}
    for match in re.finditer(
        r"\bREADU?\s+([A-Z][A-Z0-9_.-]*)\s+FROM\s+([A-Z][A-Z0-9_.-]*)\s*,",
        executable,
        flags=re.IGNORECASE,
    ):
        file_name = file_handles.get(match.group(2).upper())
        if file_name:
            record_file_bindings.setdefault(match.group(1).upper(), []).append(file_name)
    field_references = [
        {
            "record_variable": match.group(1).upper(),
            "attribute": match.group(2),
            "value_position": match.group(3),
            "line": number,
            "multivalue": match.group(3) is not None,
        }
        for number, line in lines
        for match in re.finditer(
            r"\b([A-Z][A-Z0-9_.]*)\s*<\s*(\d+)(?:\s*,\s*(\d+))?\s*>",
            line,
            flags=re.IGNORECASE,
        )
    ]
    conversion_routines = sorted(
        {
            match.upper()
            for match in re.findall(r"\b(ICONV|OCONV|FMT|ITYPE)\s*\(", executable, flags=re.IGNORECASE)
        }
    )
    business_rules = [
        {"line": number, "statement": line.strip()[:300]}
        for number, line in lines
        if re.search(
            r"\b(IF|CASE|VALIDATE|ICONV|OCONV|STATUS|DATE|LOCKED|ON\s+ERROR)\b",
            line,
            flags=re.IGNORECASE,
        )
    ]
    error_handling = [
        {"line": number, "statement": line.strip()[:300]}
        for number, line in lines
        if re.search(r"\b(ON\s+ERROR|LOCKED|THEN|ELSE)\b", line, flags=re.IGNORECASE)
    ]

    loop_depth = 0
    nested_loop_lines: list[int] = []
    reads_inside_loop: list[int] = []
    for number, line in lines:
        normalized = line.strip().upper()
        if re.match(r"^(LOOP|FOR)\b", normalized):
            if loop_depth:
                nested_loop_lines.append(number)
            loop_depth += 1
        if loop_depth and re.search(r"\b(READ|READU|OPEN)\b", line, flags=re.IGNORECASE):
            reads_inside_loop.append(number)
        if re.match(r"^(REPEAT|NEXT)\b", normalized):
            loop_depth = max(0, loop_depth - 1)

    method = next(
        (candidate for candidate in ("GET", "POST") if candidate in re.split(r"[^A-Z0-9]+", name.upper())),
        None,
    )
    service_configuration = [
        line.strip().lstrip("*!").strip()
        for line in source.splitlines()
        if re.match(r"^\s*\*+\s*SERVICE[-_ ]CONFIG(?:URATION)?\s*[:=]", line, flags=re.IGNORECASE)
    ]
    is_mvis = name.upper().startswith("MVIS.") or "RESPONSE" in {
        parameter.upper() for parameter in parameters
    }
    search_terms = dict.fromkeys(
        re.findall(r"\b[A-Z][A-Z0-9_.-]*\b", executable, flags=re.IGNORECASE)
    )
    return {
        "name": name,
        "type": program_type,
        "parameters": parameters,
        "source_path": relative_path,
        "purpose": _purpose(source, name),
        "mvis_service": (
            {
                "http_method": method,
                "inputs": [
                    parameter
                    for parameter in parameters
                    if re.sub(r"[^A-Z0-9]", "", parameter.upper()) not in OUTPUT_PARAMETERS
                ],
                "outputs": [
                    parameter
                    for parameter in parameters
                    if re.sub(r"[^A-Z0-9]", "", parameter.upper()) in OUTPUT_PARAMETERS
                ],
                "service_configuration": service_configuration,
            }
            if is_mvis
            else None
        ),
        "dependencies": {
            "called_programs": calls,
            "gosub_labels": gosubs,
            "unresolved_gosubs": [label for label in gosubs if label not in labels],
            "opened_files": literal_files,
            "record_file_bindings": record_file_bindings,
        },
        "database_operations": operations,
        "field_references": field_references,
        "conversion_routines": conversion_routines,
        "business_rule_candidates": business_rules,
        "error_handling": error_handling,
        "performance_signals": {
            "repeated_file_opens": len(operations["OPEN"]) > 1,
            "multiple_read_sites": len(operations["READ"]) + len(operations["READU"]) > 1,
            "nested_loops_at_lines": nested_loop_lines,
            "reads_or_opens_inside_loops_at_lines": reads_inside_loop,
            "select_without_with_at_lines": [
                operation["line"]
                for operation in operations["SELECT"] + operations["SSELECT"]
                if not re.search(r"\bWITH\b", operation["statement"], flags=re.IGNORECASE)
            ],
            "sort_statement_count": len(re.findall(r"\bSORT\b", executable, flags=re.IGNORECASE)),
        },
        "source_line_count": len(source.splitlines()),
        "search_text": " ".join(
            [
                name,
                _purpose(source, name),
                " ".join(literal_files),
                " ".join(calls),
                " ".join(gosubs),
                " ".join(search_terms),
            ]
        )[:5_000],
    }


# Build the cached inventory snapshot for the current account so catalog searches can reuse it.
def build_inventory(account_root: Path, include_source_text: bool = False) -> dict[str, Any]:
    # Scan BP/.BP source trees into a deterministic, source-derived catalog.
    account_root = account_root.resolve()
    programs: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    available = find_source_directories(account_root)
    if not available:
        raise FileNotFoundError("No BP or .BP source directory was found under the configured account root.")

    for _, path in iter_source_files(account_root):
        relative_path = path.relative_to(account_root).as_posix()
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                skipped.append({"source_path": relative_path, "reason": "Source exceeds the 5 MB scan limit."})
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.exception("Unable to read source file %s during inventory", path)
            skipped.append({"source_path": relative_path, "reason": str(exc)})
            continue
        program = _analyze_program(source, path, relative_path)
        if include_source_text:
            program["_source_text"] = source
        programs.append(program)

    file_names = sorted(
        {
            file_name.casefold(): file_name
            for program in programs
            for file_name in program["dependencies"]["opened_files"]
        }.values(),
        key=str.casefold,
    )
    graph_nodes: dict[str, dict[str, str]] = {}
    graph_edges: list[dict[str, str]] = []
    known_programs = {
        re.sub(r"[^A-Z0-9]", "", str(program["name"]).upper()): str(program["name"])
        for program in programs
    }
    for program in programs:
        program_id = f"program:{program['name']}"
        graph_nodes[program_id] = {"id": program_id, "type": "program"}
        if program["mvis_service"]:
            service_id = f"service:{program['name']}"
            graph_nodes[service_id] = {"id": service_id, "type": "mvis_service"}
            graph_edges.append({"from": program_id, "to": service_id, "type": "implements"})
        for file_name in program["dependencies"]["opened_files"]:
            file_id = f"file:{file_name}"
            graph_nodes[file_id] = {"id": file_id, "type": "file"}
            graph_edges.append({"from": program_id, "to": file_id, "type": "opens"})
        for called_program in program["dependencies"]["called_programs"]:
            normalized_call = re.sub(r"[^A-Z0-9]", "", called_program.upper())
            known_name = known_programs.get(normalized_call)
            called_id = f"program:{known_name}" if known_name else f"subroutine:{called_program}"
            graph_nodes.setdefault(
                called_id,
                {"id": called_id, "type": "program" if known_name else "external_subroutine"},
            )
            graph_edges.append({"from": program_id, "to": called_id, "type": "calls"})
        for label in program["dependencies"]["gosub_labels"]:
            label_id = f"gosub:{program['name']}:{label}"
            graph_nodes[label_id] = {"id": label_id, "type": "gosub"}
            graph_edges.append({"from": program_id, "to": label_id, "type": "gosub"})
        for reference in program["field_references"]:
            attribute_id = (
                f"source-field:{program['name']}:{reference['record_variable']}<{reference['attribute']}"
                + (f",{reference['value_position']}>" if reference["value_position"] else ">")
            )
            graph_nodes.setdefault(attribute_id, {"id": attribute_id, "type": "source_field_reference"})
            graph_edges.append({"from": program_id, "to": attribute_id, "type": "references"})
    generated = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": 1,
        "generated_at": generated,
        "source_root": str(account_root),
        "source_directories": [str(directory) for directory in available],
        "program_count": len(programs),
        "file_count": len(file_names),
        "programs": programs,
        "files": [
            {
                "name": name,
                "record_keys": {
                    "available": False,
                    "fields": [],
                    "message": "Record-key metadata is not exposed by the current catalog integration.",
                },
                "dictionary_fields": [],
                "index_definitions": {
                    "available": False,
                    "message": "Index definitions require an explicit UniVerse catalog integration.",
                },
                "related_programs": [
                    program["name"]
                    for program in programs
                    if name.casefold() in {item.casefold() for item in program["dependencies"]["opened_files"]}
                ],
            }
            for name in file_names
        ],
        "dependency_graph": {
            "nodes": list(graph_nodes.values()),
            "edges": graph_edges,
        },
        "limitations": [
            "Extraction is static and rule-based; business-rule candidates require human review.",
            "Dictionary attributes, record keys, and indexes are not inferred from program source.",
            "MVIS service configuration is reported only when declared in scanned source.",
            "Semantic retrieval uses local lexical signals from parsed source and metadata; no external embeddings are sent.",
        ],
        "skipped_sources": skipped,
    }


# Persist a built inventory to disk so later lookups do not need to re-scan source trees.
def write_inventory(inventory: dict[str, Any], destination: Path) -> None:
    # Persist the catalog atomically without storing original source contents.
    destination = destination.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(inventory, stream, ensure_ascii=True, separators=(",", ":"))
        temporary_path.replace(destination)
    except OSError:
        temporary_path.unlink(missing_ok=True)
        raise


# Read a previously generated inventory file back into memory for exact or semantic search.
def read_inventory(source: Path) -> dict[str, Any]:
    # Load an existing inventory and report malformed or missing catalog files.
    with source.expanduser().resolve().open("r", encoding="utf-8") as stream:
        result = json.load(stream)
    if not isinstance(result, dict) or result.get("schema_version") != 1:
        raise ValueError("The inventory file has an unsupported schema.")
    for program in result.get("programs", []):
        service = program.get("mvis_service")
        if isinstance(service, dict):
            service.pop("endpoint", None)
            service.pop("endpoint_status", None)
    graph = result.get("dependency_graph")
    if isinstance(graph, dict):
        nodes = graph.get("nodes", [])
        endpoint_ids = {
            node.get("id")
            for node in nodes
            if isinstance(node, dict) and node.get("type") == "endpoint"
        }
        graph["nodes"] = [
            node for node in nodes
            if not isinstance(node, dict) or node.get("type") != "endpoint"
        ]
        graph["edges"] = [
            edge for edge in graph.get("edges", [])
            if not isinstance(edge, dict)
            or (
                edge.get("type") != "exposes"
                and edge.get("from") not in endpoint_ids
                and edge.get("to") not in endpoint_ids
            )
        ]
    limitations = result.get("limitations")
    if isinstance(limitations, list):
        result["limitations"] = [
            item for item in limitations
            if not isinstance(item, str) or "endpoint" not in item.casefold()
        ]
    return result


# Search the in-memory inventory in the selected mode and cap the result set for the caller.
def search_inventory(inventory: dict[str, Any], query: str, mode: str, limit: int) -> list[dict[str, Any]]:
    # Rank indexed program descriptions and identifiers using local lexical matching.
    tokens = [token.casefold() for token in re.findall(r"[A-Za-z0-9_.-]+", query) if len(token) > 1]
    if not tokens:
        return []
    exact = query.strip().casefold()
    results: list[dict[str, Any]] = []
    for program in inventory.get("programs", []):
        searchable = str(program.get("search_text", "")).casefold()
        exact_match = exact in str(program.get("name", "")).casefold() or exact in str(program.get("source_path", "")).casefold()
        matched = [token for token in dict.fromkeys(tokens) if token in searchable]
        if mode == "exact":
            if exact not in searchable:
                continue
            score = 1.0
        else:
            if not matched and not exact_match:
                continue
            score = (len(matched) / len(set(tokens))) + (1.0 if exact_match else 0.0)
        results.append(
            {
                "name": program.get("name"),
                "source_path": program.get("source_path"),
                "purpose": program.get("purpose"),
                "matched_terms": matched,
                "match_type": "exact" if exact_match and mode != "semantic" else "lexical-semantic",
                "score": round(score, 3),
            }
        )
    return sorted(results, key=lambda item: (-float(item["score"]), str(item["source_path"]).casefold()))[:limit]


# Perform a literal-match search over indexed program, field, and dependency metadata.
def search_exact_inventory(
    inventory: dict[str, Any],
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    # Match exact names across program, file, dictionary, and dependency metadata.
    normalized_query = query.strip().casefold()
    if not normalized_query:
        return []
    matches: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    # Append each matching catalog entity only once.
    def add_match(entity_type: str, name: str, source_path: str = "", detail: str = "") -> None:
        key = (entity_type, f"{source_path}:{name}".casefold())
        if normalized_query not in name.casefold() or key in seen:
            return
        seen.add(key)
        matches.append({
            "file": source_path,
            "line": 0,
            "text": f"{entity_type}: {name}" + (f" ({detail})" if detail else ""),
            "entity_type": entity_type,
        })

    for program in inventory.get("programs", []):
        name = str(program.get("name", ""))
        source_path = str(program.get("source_path", ""))
        add_match("program", name, source_path, str(program.get("purpose", "")))
        add_match("source file", source_path, source_path)
        for parameter in program.get("parameters", []):
            add_match("program parameter", str(parameter), source_path)
        service = program.get("mvis_service") or {}
        if isinstance(service, dict):
            for parameter in service.get("inputs", []):
                add_match("service input", str(parameter), source_path)
            for field_name in service.get("outputs", []):
                add_match("service output", str(field_name), source_path)
        dependencies = program.get("dependencies") or {}
        for file_name in dependencies.get("opened_files", []):
            add_match("file", str(file_name), source_path)
        for called_program in dependencies.get("called_programs", []):
            add_match("program dependency", str(called_program), source_path)
        for label in dependencies.get("gosub_labels", []):
            add_match("internal routine", str(label), source_path)

    for file_entry in inventory.get("files", []):
        file_name = str(file_entry.get("name", ""))
        add_match("file", file_name)
        for field in file_entry.get("dictionary_fields", []):
            add_match("dictionary field", str(field.get("name", "")), detail=file_name)

    return matches[:limit]
