from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import PurePath
from typing import Any

from . import analyze, parse_source


_FACT_GROUPS = (
    "inputs",
    "files",
    "operations",
    "selections",
    "outputs",
    "calls",
    "error_handling",
    "validations",
    "includes",
    "equates",
    "unresolved_facts",
    "invalid_facts",
)


def _walk(statements):
    for statement in statements:
        yield statement
        yield from _walk(statement.children)
        yield from _walk(statement.alternate)


def _normalize(value: object) -> str:
    name = str(value or "").strip().strip('"\'')
    name = PurePath(name.replace("\\", "/")).name
    name = re.sub(r"\.(BP|BAS|INC)$", "", name, flags=re.IGNORECASE)
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def _exact_identity(value: object) -> str:
    """Preserve UniVerse/punctuation distinctions for file and source identifiers."""
    name = str(value or "").strip().strip('"\'')
    return name.casefold()


def _constant(value: object) -> str | None:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] in {"'", '"'} and text[-1] == text[0]:
        quote = text[0]
        return text[1:-1].replace(quote * 2, quote)
    if text and re.fullmatch(r"[A-Za-z0-9_.-]+", text):
        return text
    return None


def _fact_dict(fact) -> dict[str, Any]:
    item = asdict(fact)
    item["location"] = asdict(fact.location)
    return item


def analyze_source(source: str, inventory_name: str = "") -> dict[str, Any]:
    parsed = parse_source(source)
    semantic = analyze(parsed)
    dynamic_reaching: dict[tuple[int, int], dict[str, Any]] = {}
    lineage_events: list[dict[str, Any]] = []
    execute_facts: list[dict[str, Any]] = []

    def merge_states(*states: dict[str, set[str]]) -> dict[str, set[str]]:
        merged: dict[str, set[str]] = {}
        keys = set().union(*(state.keys() for state in states)) if states else set()
        for key in keys:
            merged[key] = set().union(*(state.get(key, set()) for state in states))
        return merged

    def process_flow(
        statements: list[Any],
        state: dict[str, set[str]],
        branch_scope: tuple[str, ...] = (),
    ) -> dict[str, set[str]]:
        current = {key: set(values) for key, values in state.items()}
        for statement in statements:
            if statement.kind == "assignment":
                target = str(statement.attributes.get("target") or "")
                key = _normalize(target)
                constant = _constant(statement.attributes.get("value"))
                raw_value = str(statement.attributes.get("value") or "")
                if constant is None and ":" in raw_value:
                    pieces = [
                        piece.strip().strip("\"'")
                        for piece in raw_value.split(":")
                        if piece.strip()
                    ]
                    substituted = []
                    unresolved_variables = []
                    for piece in pieces:
                        piece_key = _normalize(piece)
                        reaching = sorted(current.get(piece_key, set()), key=str.casefold)
                        if len(reaching) == 1:
                            substituted.append(reaching[0])
                        elif piece.startswith('"') or piece.startswith("'"):
                            substituted.append(piece.strip("\"'"))
                        else:
                            unresolved_variables.append(piece)
                    constant = "".join(substituted) if substituted and not unresolved_variables else None
                if key:
                    current[key] = {constant} if constant else set()
                lineage_events.append({
                    "kind": "assignment",
                    "target": target,
                    "value": str(statement.attributes.get("value") or ""),
                    "constant": constant,
                    "line": statement.location.line,
                    "branch_scope": list(branch_scope),
                    "reaching_values": sorted(current.get(key, set()), key=str.casefold),
                })
            elif statement.kind == "equate":
                key = _normalize(statement.attributes.get("name"))
                constant = _constant(statement.attributes.get("value"))
                if key and constant:
                    current[key] = {constant}
                lineage_events.append({
                    "kind": "equate",
                    "target": str(statement.attributes.get("name") or ""),
                    "value": str(statement.attributes.get("value") or ""),
                    "constant": constant,
                    "line": statement.location.line,
                    "branch_scope": list(branch_scope),
                    "reaching_values": sorted(current.get(key, set()), key=str.casefold),
                })
            elif statement.kind == "call":
                if statement.attributes.get("dynamic"):
                    target = str(statement.attributes.get("target") or "").lstrip("@")
                    key = _normalize(target)
                    values = sorted(current.get(key, set()), key=str.casefold)
                    dynamic_reaching[(statement.location.line, statement.location.column)] = {
                        "reaching_values": values,
                        "resolution_status": (
                            "resolved" if len(values) == 1
                            else "ambiguous" if len(values) > 1
                            else "unresolved"
                        ),
                    }
                lineage_events.append({
                    "kind": "call",
                    "target": str(statement.attributes.get("target") or ""),
                    "arguments": list(statement.attributes.get("arguments") or []),
                    "returning": statement.attributes.get("returning"),
                    "dynamic": bool(statement.attributes.get("dynamic")),
                    "line": statement.location.line,
                    "branch_scope": list(branch_scope),
                })
            elif statement.kind == "command" and str(statement.attributes.get("command") or "").upper() == "EXECUTE":
                operands = str(statement.attributes.get("operands") or "")
                identifiers = re.findall(r"[A-Za-z][A-Za-z0-9_.-]*", operands)
                substitutions = {}
                unresolved = []
                for identifier in identifiers:
                    key = _normalize(identifier)
                    values = sorted(current.get(key, set()), key=str.casefold)
                    if len(values) == 1:
                        substitutions[identifier] = values[0]
                    elif len(values) > 1:
                        unresolved.append({
                            "variable": identifier,
                            "possible_values": values,
                            "status": "ambiguous",
                        })
                    elif identifier.upper() not in {"SELECT", "SSELECT", "WITH", "AND", "OR"}:
                        unresolved.append({
                            "variable": identifier,
                            "possible_values": [],
                            "status": "unresolved",
                        })
                execute_facts.append({
                    "kind": "execute",
                    "target": operands,
                    "constructed_from_current_state": bool(substitutions),
                    "result_list": (
                        next(
                            (
                                str(item.attributes.get("target") or "")
                                for item in statements
                                if item.location.line > statement.location.line
                                and item.location.line <= statement.location.line + 20
                                and item.raw.upper().startswith("TO ")
                            ),
                            None,
                        )
                    ),
                    "execution_outcome": "unresolved",
                    "selection_kind": (
                        "select"
                        if re.search(r"\b(?:S?SELECT)\b", operands, re.IGNORECASE)
                        else "unresolved"
                    ),
                    "substitutions": substitutions,
                    "unresolved": unresolved,
                    "status": (
                        "executed_with_ambiguity" if unresolved
                        else "executed"
                    ),
                    "selection": bool(re.search(r"\b(?:S?SELECT)\b", operands, re.IGNORECASE)),
                    "line": statement.location.line,
                    "branch_scope": list(branch_scope),
                })
                lineage_events.append({
                    "kind": "execute",
                    "target": operands,
                    "line": statement.location.line,
                    "branch_scope": list(branch_scope),
                })
            if statement.kind in {"if", "loop", "for", "case", "case_branch", "while", "until"}:
                child_state = {key: set(values) for key, values in current.items()}
                child_result = process_flow(
                    statement.children,
                    child_state,
                    (*branch_scope, f"{statement.kind}:{statement.location.line}:primary"),
                )
                alternate_result = (
                    process_flow(
                        statement.alternate,
                        {key: set(values) for key, values in current.items()},
                        (*branch_scope, f"{statement.kind}:{statement.location.line}:alternate"),
                    )
                    if statement.alternate
                    else {key: set(values) for key, values in current.items()}
                )
                current = merge_states(child_result, alternate_result)
        return current

    process_flow(list(parsed.program.body), {})
    statements = list(_walk(parsed.program.body))
    for fact in execute_facts:
        line = int(fact["line"])
        following = [
            statement
            for statement in statements
            if statement.location.line > line
            and statement.location.line <= line + 100
        ]
        fact["readnext_consumed"] = any(
            re.search(r"\bREADNEXT\b", statement.raw, re.IGNORECASE)
            for statement in following
        )
        fact["record_read_consumed"] = any(
            re.search(r"\bREAD(?:U|V|VU|L)?\b", statement.raw, re.IGNORECASE)
            for statement in following
        )
        fact["result_status"] = (
            "captured_and_consumed"
            if fact["readnext_consumed"] or fact["record_read_consumed"]
            else "captured_execution_unconsumed"
            if fact["result_list"]
            else "outcome_unresolved"
        )
    for fact in semantic.calls:
        if fact.kind == "call" and fact.details.get("dynamic"):
            location = (fact.location.line, fact.location.column)
            fact.details.update(dynamic_reaching.get(location, {
                "reaching_values": [],
                "resolution_status": "unresolved",
            }))
    assignments = []
    control_flow = []
    for statement in _walk(parsed.program.body):
        if statement.kind == "assignment":
            assignments.append({
                "target": str(statement.attributes.get("target") or ""),
                "value": str(statement.attributes.get("value") or ""),
                "constant": _constant(statement.attributes.get("value")),
                "evidence": statement.raw,
                "location": asdict(statement.location),
            })
        if statement.kind in {
            "if",
            "loop",
            "for",
            "case",
            "case_branch",
            "while",
            "until",
        }:
            control_flow.append({
                "kind": statement.kind,
                "evidence": statement.raw,
                "condition": str(statement.attributes.get("condition") or ""),
                "location": asdict(statement.location),
            })

    return {
        "program_name": semantic.program_name or inventory_name,
        "inventory_name": inventory_name,
        "program_type": semantic.program_type,
        "parameters": list(parsed.program.parameters),
        "parse_status": semantic.parse_status,
        "diagnostics": [asdict(item) for item in semantic.diagnostics],
        "labels": sorted({
            token.text.rstrip(":")
            for token in parsed.tokens
            if token.kind == "label"
        }, key=str.casefold),
        "assignments": assignments,
        "lineage_events": lineage_events,
        "execute_facts": execute_facts,
        "control_flow": control_flow,
        "facts": {
            group: [_fact_dict(fact) for fact in getattr(semantic, group)]
            for group in _FACT_GROUPS
        },
    }


def _location(fact: dict[str, Any]) -> dict[str, int]:
    location = fact.get("location")
    if isinstance(location, dict):
        return {
            key: int(location.get(key, 0))
            for key in ("line", "column", "end_line", "end_column")
        }
    return {"line": 0, "column": 0, "end_line": 0, "end_column": 0}


def _edge_id(edge: dict[str, Any]) -> str:
    encoded = json.dumps(edge, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_dependency_graph(
    analyses: list[dict[str, Any]],
    source_files: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    program_aliases: dict[str, set[str]] = {}
    source_file_aliases: dict[str, set[str]] = {}
    programs_by_identity = {
        str(item["canonical_identity"]): item
        for item in analyses
    }
    sources_by_identity = {
        str(item.get("canonical_identity", "")): item
        for item in source_files
        if item.get("canonical_identity")
        and str(item.get("discovery_status", "discovered")) != "deleted"
    }

    def add_node(
        node_id: str,
        node_type: str,
        name: str,
        metadata: dict[str, Any],
    ) -> str:
        nodes.setdefault(node_id, {
            "node_id": node_id,
            "node_type": node_type,
            "name": name,
            "metadata": metadata,
        })
        return node_id

    for analysis_row in analyses:
        identity = str(analysis_row["canonical_identity"])
        analysis = analysis_row["analysis"]
        name = str(analysis.get("program_name") or analysis.get("inventory_name") or identity)
        program_id = f"program:{identity}"
        add_node(program_id, "program", name, {
            "canonical_identity": identity,
            "source_path": analysis_row.get("source_path", ""),
            "content_hash": analysis_row.get("content_hash", ""),
            "program_type": analysis.get("program_type", "UNKNOWN"),
            "parse_status": analysis.get("parse_status", "invalid"),
            "inventory_name": analysis.get("inventory_name", ""),
        })
        aliases = {
            _normalize(name),
            _normalize(analysis.get("inventory_name")),
        }
        source = sources_by_identity.get(identity, {})
        aliases.add(_normalize(source.get("relative_source_path", "")))
        aliases.discard("")
        for alias in aliases:
            program_aliases.setdefault(alias, set()).add(identity)

    for source in sources_by_identity.values():
        if str(source.get("file_type", "")).casefold() not in {"include", "configuration"}:
            continue
        identity = str(source["canonical_identity"])
        name = str(source.get("relative_source_path") or source.get("canonical_path") or identity)
        aliases = {
            _normalize(name),
            _normalize(source.get("canonical_path", "")),
            _exact_identity(name),
            _exact_identity(source.get("canonical_path", "")),
        }
        for alias in aliases:
            if alias:
                source_file_aliases.setdefault(alias, set()).add(identity)

    def append_edge(
        source_id: str,
        target_id: str,
        relationship: str,
        analysis_row: dict[str, Any],
        evidence: str,
        location: dict[str, int],
        confidence: str,
        resolution_status: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        edge = {
            "from_node": source_id,
            "to_node": target_id,
            "relationship": relationship,
            "source_identity": analysis_row["canonical_identity"],
            "source_path": analysis_row.get("source_path", ""),
            "source_hash": analysis_row.get("content_hash", ""),
            "evidence": evidence,
            "location": location,
            "confidence": confidence,
            "resolution_status": resolution_status,
            "details": details or {},
        }
        edge["edge_id"] = _edge_id(edge)
        edges.append(edge)

    for analysis_row in analyses:
        identity = str(analysis_row["canonical_identity"])
        analysis = analysis_row["analysis"]
        facts = analysis.get("facts", {})
        program_id = f"program:{identity}"
        labels = {_normalize(label) for label in analysis.get("labels", [])}
        constants: dict[str, set[str]] = {}
        for fact in facts.get("equates", []):
            value = _constant(fact.get("details", {}).get("equate_value"))
            key = _normalize(fact.get("value"))
            if value and key:
                constants.setdefault(key, set()).add(value)
        for assignment in analysis.get("assignments", []):
            value = assignment.get("constant")
            key = _normalize(assignment.get("target"))
            if value and key:
                constants.setdefault(key, set()).add(str(value))

        for fact in facts.get("inputs", []):
            if fact.get("kind") != "parameter":
                continue
            name = str(fact.get("value") or "")
            parameter_id = f"parameter:{identity}:{_normalize(name)}"
            add_node(parameter_id, "parameter", name, {
                "program_identity": identity,
                "status": fact.get("status", "direct"),
                "details": fact.get("details", {}),
            })
            append_edge(
                program_id,
                parameter_id,
                "declares_parameter",
                analysis_row,
                str(fact.get("evidence", "")),
                _location(fact),
                str(fact.get("status", "direct")),
                "source_evidence",
                {"usage": fact.get("details", {})},
            )

        for fact in facts.get("calls", []):
            kind = str(fact.get("kind", "call"))
            target_name = str(fact.get("value", "")).strip()
            location = _location(fact)
            details = fact.get("details", {})
            if kind in {"gosub", "goto"}:
                resolved = _normalize(target_name) in labels
                label_id = f"label:{identity}:{_normalize(target_name)}"
                add_node(label_id, "local_label", target_name, {
                    "program_identity": identity,
                    "resolved": resolved,
                })
                append_edge(
                    program_id,
                    label_id,
                    kind,
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    str(fact.get("status", "direct")),
                    "resolved" if resolved else "unresolved",
                )
                continue

            dynamic = bool(details.get("dynamic"))
            resolved_name = target_name
            confidence = "direct"
            candidates = set()
            dynamic_resolution = None
            if dynamic:
                variable = _normalize(target_name.lstrip("@"))
                values = set(details.get("reaching_values") or [])
                if not values:
                    # Compatibility fallback for older persisted analyses: never scan
                    # assignments from the whole program.
                    values = set()
                if len(values) == 1:
                    resolved_name = next(iter(values))
                    confidence = "inferred"
                    candidates = program_aliases.get(_normalize(resolved_name), set())
                elif len(values) > 1:
                    candidates = set().union(*(
                        program_aliases.get(_normalize(value), set())
                        for value in values
                    ))
                    confidence = "unresolved"
                    dynamic_resolution = "ambiguous"
                else:
                    candidates = set()
                    confidence = "unresolved"
                    dynamic_resolution = "unresolved"
            else:
                candidates = program_aliases.get(_normalize(resolved_name), set())

            if len(candidates) == 1 and dynamic_resolution is None:
                target_identity = next(iter(candidates))
                target_id = f"program:{target_identity}"
                resolution = "resolved" if not dynamic else "inferred"
                append_edge(
                    program_id,
                    target_id,
                    "calls",
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    confidence,
                    resolution,
                    {
                        "target": target_name,
                        "resolved_name": resolved_name,
                        "dynamic": dynamic,
                        "arguments": details.get("arguments", []),
                        "returning": details.get("returning"),
                        "call_classification": (
                            "resolved_dynamic" if dynamic else "resolved_local"
                        ),
                    },
                )
                target_analysis = programs_by_identity[target_identity]["analysis"]
                target_parameters = [
                    item for item in target_analysis.get("facts", {}).get("inputs", [])
                    if item.get("kind") == "parameter"
                ]
                arguments = list(details.get("arguments") or [])
                for position, (argument, parameter) in enumerate(
                    zip(arguments, target_parameters), start=1
                ):
                    parameter_name = str(parameter.get("value") or "")
                    parameter_id = f"parameter:{target_identity}:{_normalize(parameter_name)}"
                    argument_id = (
                        f"argument:{identity}:{location['line']}:{location['column']}:{position}"
                    )
                    add_node(argument_id, "call_argument", str(argument), {
                        "program_identity": identity,
                        "position": position,
                        "callee_identity": target_identity,
                        "callee_parameter": parameter_name,
                        "argument_source": str(argument),
                        "reaching_assignment_evidence": [
                            item
                            for item in analysis.get("assignments", [])
                            if str(item.get("target") or "").strip().casefold()
                            == str(argument).strip().casefold()
                        ],
                    })
                    add_node(parameter_id, "parameter", parameter_name, {
                        "program_identity": target_identity,
                        "status": parameter.get("status", "direct"),
                        "details": parameter.get("details", {}),
                    })
                    append_edge(
                        program_id,
                        argument_id,
                        "passes_argument",
                        analysis_row,
                        str(fact.get("evidence", "")),
                        location,
                        "direct",
                        "source_evidence",
                        {"position": position, "callee_parameter": parameter_name},
                    )
                    usage = parameter.get("details", {}).get("access", "unused")
                    flow_details = {
                        "position": position,
                        "callee_parameter": parameter_name,
                        "callee_parameter_usage": usage,
                        "direction_limit": "Parameter direction is inferred from observed reads and writes.",
                        "argument_lineage": [
                            item
                            for item in analysis.get("assignments", [])
                            if str(item.get("target") or "").strip().casefold()
                            == str(argument).strip().casefold()
                        ],
                    }
                    if usage in {"read", "read_write"}:
                        append_edge(
                            argument_id,
                            parameter_id,
                            "data_flow",
                            analysis_row,
                            str(fact.get("evidence", "")),
                            location,
                            "inferred",
                            "inferred",
                            flow_details,
                        )
                    if usage in {"write", "read_write"}:
                        append_edge(
                            parameter_id,
                            argument_id,
                            "data_flow",
                            analysis_row,
                            str(fact.get("evidence", "")),
                            location,
                            "inferred",
                            "inferred",
                            flow_details,
                        )
                returning = details.get("returning")
                if returning:
                    target_analysis = programs_by_identity[target_identity]["analysis"]
                    target_outputs = target_analysis.get("facts", {}).get("outputs", [])
                    verified_return = any(
                        item.get("kind") in {"return_value", "assigned_parameter"}
                        for item in target_outputs
                    )
                    returning_id = f"variable:{identity}:{_normalize(returning)}"
                    add_node(returning_id, "variable", str(returning), {
                        "program_identity": identity,
                    })
                    append_edge(
                        target_id,
                        returning_id,
                        "returns_into",
                        analysis_row,
                        str(fact.get("evidence", "")),
                        location,
                        "direct" if verified_return else "inferred",
                        "source_evidence" if verified_return else "inferred",
                        {
                            "returning_variable": returning,
                            "callee_return_verified": verified_return,
                        },
                    )
            else:
                resolution = dynamic_resolution or (
                    "ambiguous" if len(candidates) > 1 else "unresolved"
                )
                known_external = False
                for source in sources_by_identity.values():
                    evidence_names = (
                        source.get("known_external_routines"),
                        source.get("external_routines"),
                        source.get("external_calls"),
                    )
                    for evidence in evidence_names:
                        if isinstance(evidence, (list, tuple, set)):
                            known_external = known_external or any(
                                _normalize(item) == _normalize(target_name)
                                for item in evidence
                            )
                        elif isinstance(evidence, str):
                            known_external = known_external or (
                                _normalize(evidence) == _normalize(target_name)
                            )
                if not dynamic and known_external:
                    resolution = "known_external"
                target_id = (
                    f"unresolved:{identity}:call:{location['line']}:{location['column']}"
                )
                add_node(target_id, "known_external_routine" if known_external else "unresolved_target", target_name, {
                    "candidate_identities": sorted(candidates),
                    "dynamic": dynamic,
                    "resolution_status": resolution,
                })
                append_edge(
                    program_id,
                    target_id,
                    "calls",
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    confidence,
                    resolution,
                    {
                        "target": target_name,
                        "resolved_name": resolved_name,
                        "dynamic": dynamic,
                        "arguments": details.get("arguments", []),
                        "returning": details.get("returning"),
                        "call_classification": (
                            "known_external" if resolution == "known_external"
                            else "ambiguous_local" if resolution == "ambiguous"
                            else "unknown_unresolved"
                        ),
                    },
                )

        for fact in facts.get("includes", []):
            target_name = str(fact.get("value") or "")
            location = _location(fact)
            candidates: set[str] = set()
            containing = sources_by_identity.get(identity, {})
            containing_path = str(containing.get("canonical_path", "")).replace("\\", "/")
            containing_library = containing_path.rsplit("/", 1)[0].casefold() if containing_path else ""

            target_text = target_name.strip().strip('"\'').replace("\\", "/")
            for source_identity, source in sources_by_identity.items():
                if str(source.get("file_type", "")).casefold() not in {"include", "configuration"}:
                    continue
                canonical_path = str(source.get("canonical_path", "")).replace("\\", "/")
                relative_path = str(source.get("relative_source_path", "")).replace("\\", "/")
                source_library = canonical_path.rsplit("/", 1)[0].casefold() if canonical_path else ""
                if containing_library and source_library == containing_library:
                    if _exact_identity(canonical_path.rsplit("/", 1)[-1]) == _exact_identity(target_text):
                        candidates.add(source_identity)
                    elif _exact_identity(relative_path) == _exact_identity(target_text):
                        candidates.add(source_identity)
            if not candidates:
                exact_candidates = source_file_aliases.get(_exact_identity(target_text), set())
                if len(exact_candidates) == 1:
                    candidates = exact_candidates
                elif len(exact_candidates) > 1:
                    candidates = exact_candidates
            if len(candidates) == 1:
                target_identity = next(iter(candidates))
                source = sources_by_identity[target_identity]
                target_id = f"source_file:{target_identity}"
                add_node(target_id, "include_file", target_name, {
                    "canonical_identity": target_identity,
                    "source_path": source.get("relative_source_path", ""),
                    "content_hash": source.get("content_hash", ""),
                })
                resolution = "resolved"
            else:
                resolution = "ambiguous" if len(candidates) > 1 else "unresolved"
                target_id = (
                    f"unresolved:{identity}:include:{location['line']}:{location['column']}"
                )
                add_node(target_id, "unresolved_include", target_name, {
                    "candidate_identities": sorted(candidates),
                    "resolution_status": resolution,
                })
            append_edge(
                program_id,
                target_id,
                "includes",
                analysis_row,
                str(fact.get("evidence", "")),
                location,
                str(fact.get("status", "direct")),
                resolution,
                {"target": target_name},
            )

        for fact in facts.get("files", []):
            file_name = str(fact.get("value") or "")
            if not file_name:
                continue
            exact_file_name = file_name.strip().strip('"\'')
            details = fact.get("details", {})
            candidates = list(details.get("candidate_files") or [])
            resolution_status = str(details.get("resolution_status") or "")
            if len(candidates) == 1:
                exact_file_name = candidates[0].strip().strip('"\'')
                file_id = f"universe_file:{exact_file_name.casefold()}"
                add_node(file_id, "universe_file", exact_file_name, {
                    "existence": "not verified by source analysis",
                })
                append_edge(
                    program_id,
                    file_id,
                    "accesses_file",
                    analysis_row,
                    str(fact.get("evidence", "")),
                    _location(fact),
                    str(fact.get("status", "direct")),
                    "source_reference",
                    {
                        "operation": details.get("operation"),
                        "handle": details.get("handle"),
                        "dictionary": details.get("dictionary", False),
                    },
                )
            elif len(candidates) > 1:
                location = _location(fact)
                file_id = (
                    f"unresolved:{identity}:file:{location['line']}:{location['column']}"
                )
                add_node(file_id, "unresolved_file", exact_file_name or "ambiguous handle", {
                    "candidate_files": candidates,
                    "resolution_status": "ambiguous",
                })
                append_edge(
                    program_id,
                    file_id,
                    "accesses_file",
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    "inferred",
                    "ambiguous",
                    {
                        "operation": details.get("operation"),
                        "handle": details.get("handle"),
                        "candidate_files": candidates,
                    },
                )
            elif details.get("handle"):
                location = _location(fact)
                file_id = (
                    f"unresolved:{identity}:file:{location['line']}:{location['column']}"
                )
                add_node(file_id, "unresolved_file", str(details.get("handle")), {
                    "handle": details.get("handle"),
                    "resolution_status": "unresolved",
                })
                append_edge(
                    program_id,
                    file_id,
                    "accesses_file",
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    "unresolved",
                    "unresolved",
                    {
                        "operation": details.get("operation"),
                        "handle": details.get("handle"),
                    },
                )

        for fact in facts.get("selections", []):
            location = _location(fact)
            selection_id = (
                f"selection:{identity}:{location['line']}:{location['column']}"
            )
            add_node(selection_id, "selection", str(fact.get("value") or ""), {
                "details": fact.get("details", {}),
            })
            append_edge(
                program_id,
                selection_id,
                "selects_by",
                analysis_row,
                str(fact.get("evidence", "")),
                location,
                str(fact.get("status", "direct")),
                "source_evidence",
                fact.get("details", {}),
            )

        for group, relationship, node_type in (
            ("validations", "validates", "validation"),
            ("error_handling", "handles_error", "error_handling"),
            ("outputs", "produces", "output"),
        ):
            for fact in facts.get(group, []):
                location = _location(fact)
                kind = str(fact.get("kind", group))
                value = str(fact.get("value", ""))
                fact_id = (
                    f"{node_type}:{identity}:{location['line']}:{location['column']}:{kind}"
                )
                add_node(fact_id, node_type, value, {
                    "kind": kind,
                    "status": fact.get("status", "direct"),
                    "details": fact.get("details", {}),
                })
                append_edge(
                    program_id,
                    fact_id,
                    relationship,
                    analysis_row,
                    str(fact.get("evidence", "")),
                    location,
                    str(fact.get("status", "direct")),
                    "source_evidence",
                    fact.get("details", {}),
                )
                if group == "outputs" and kind == "assigned_parameter":
                    parameter_id = f"parameter:{identity}:{_normalize(value)}"
                    add_node(parameter_id, "parameter", value, {
                        "program_identity": identity,
                        "usage": "write observed",
                    })
                    append_edge(
                        program_id,
                        parameter_id,
                        "writes_parameter",
                        analysis_row,
                        str(fact.get("evidence", "")),
                        location,
                        str(fact.get("status", "inferred")),
                        "source_evidence",
                        fact.get("details", {}),
                    )

        for control in analysis.get("control_flow", []):
            location = _location(control)
            kind = str(control.get("kind", "control_flow"))
            control_id = (
                f"control:{identity}:{location['line']}:{location['column']}:{kind}"
            )
            add_node(control_id, "control_flow", kind, {
                "condition": control.get("condition", ""),
            })
            append_edge(
                program_id,
                control_id,
                "contains_control_flow",
                analysis_row,
                str(control.get("evidence", "")),
                location,
                "direct",
                "source_evidence",
            )

    return list(nodes.values()), edges
