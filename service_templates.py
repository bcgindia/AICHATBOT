# Read-only service-generation templates and validation rules that keep generated UniBasic source safe.
"""Editable service-generation template catalog and read-only source checks."""

from __future__ import annotations

import re
from typing import Any


STANDARD_PATTERNS = {
    "input_validation": (
        "Check required and optional inputs before any file operation; reject unsafe values before constructing SELECT."
    ),
    "file_handling": (
        "Use explicit OPEN failure branches and close every successfully opened file on every exit path."
    ),
    "record_selection": (
        "Use only dictionary-validated fields and preserve the specified selection semantics; never infer keys or joins."
    ),
    "error_handling": (
        "Define distinct validation, file, record-not-found, and lock-conflict outcomes where applicable."
    ),
    "response_construction": (
        "Escape JSON strings, preserve the contract's object/array/null behavior, and confirm external data types."
    ),
    "logging": (
        "Reuse the application's approved UniVerse logging pattern if available; do not invent a logging subroutine."
    ),
}


SERVICE_TEMPLATES: dict[str, dict[str, Any]] = {
    "single_record_get": {
        "name": "Single-record GET",
        "availability": "supported",
        "selection": "GET with one @ID or record-key equality predicate",
        "source_skeleton": (
            "Validate the required record key; OPEN {{FILE}} TO DATA.FILE ELSE <error response>; "
            "READ REC FROM DATA.FILE, {{VERIFIED_RECORD_KEY}} ELSE <not-found response>; "
            "map requested REC<attribute> values; GOSUB {{APPROVED_JSON_ESCAPE}} for each value; "
            "CLOSE DATA.FILE; RETURN."
        ),
        "guidance": (
            "Validate the required key before opening the file. Use OPEN with explicit ELSE handling, "
            "READ the one record with explicit ELSE handling, map only requested dictionary fields, "
            "and return a not-found response without scanning the file. Use this only when dictionary/"
            "environment evidence confirms the input is the record key."
        ),
    },
    "filter_get": {
        "name": "Filter-based GET",
        "availability": "supported",
        "selection": "GET with one or more supported dictionary equality predicates",
        "source_skeleton": (
            "Validate required inputs; OPEN {{FILE}} TO DATA.FILE ELSE <error response>; "
            "build SELECT.COMMAND only from validated dictionary fields and escaped/validated inputs; "
            "EXECUTE SELECT.COMMAND RTNLIST SELECT.LIST; LOOP / READNEXT RECORD.ID FROM SELECT.LIST "
            "ELSE EXIT / READ REC FROM DATA.FILE, RECORD.ID ELSE CONTINUE / map REC<attribute> values "
            "through {{APPROVED_JSON_ESCAPE}} / REPEAT; CLOSE DATA.FILE; RETURN."
        ),
        "guidance": (
            "Validate all required and supplied optional filter values before building the SELECT. "
            "Use only dictionary-validated fields and bound input values, explicitly handle OPEN/SELECT/"
            "READ failures, iterate a bounded result set where paging is specified, and construct escaped JSON."
        ),
    },
    "multi_file_extraction": {
        "name": "Multi-file extraction",
        "availability": "gated",
        "selection": "Requires explicit primary/secondary file bindings and join/cardinality rules",
        "source_skeleton": (
            "Validate declared inputs; OPEN {{PRIMARY_FILE}} TO PRIMARY.FILE ELSE <error and return>; "
            "OPEN {{SECONDARY_FILE}} TO SECONDARY.FILE ELSE <close PRIMARY.FILE, error, return>; "
            "select/read primary records; READ secondary records only via the declared key binding; "
            "handle missing records and multivalue alignment per the contract; escape mapped values; "
            "close both files on every exit."
        ),
        "guidance": (
            "Open every declared file with its own error branch. Follow only explicitly specified key "
            "bindings; do not infer joins. Define missing-secondary-record behavior, multivalue alignment, "
            "resource limits, output mappings, and close behavior for every opened file before generation. "
            "Use the approved application logging routine for failures; do not invent one."
        ),
    },
    "post_controlled_update": {
        "name": "POST with validated controlled updates",
        "availability": "gated",
        "selection": "Requires an explicit update allowlist, record key, and business-rule contract",
        "source_skeleton": (
            "Parse and validate every request value; reject unknown fields; confirm changed attributes are in "
            "{{UPDATE_ALLOWLIST}}; OPEN {{FILE}} TO DATA.FILE ELSE <error>; "
            "READU REC FROM DATA.FILE, {{RECORD_KEY}} LOCKED <locked response> THEN <apply approved changes "
            "and WRITE REC ON DATA.FILE, RECORD.ID> ELSE <not-found/error response>; "
            "release locks and close files on every branch; return escaped JSON."
        ),
        "guidance": (
            "Validate the complete request before acquiring a record lock. Restrict changed attributes to "
            "an explicit allowlist; use READU with explicit THEN/ELSE/LOCKED handling; perform no WRITE "
            "before all checks pass; release locks on every exit; and report update outcome. This template "
            "must not be used by the current read-only generator. Use the approved application logging routine "
            "for failures; do not invent one."
        ),
    },
}


# Return a reusable generation template together with the shared service-quality standards.
def get_template(template_id: str) -> dict[str, Any]:
    """Return an editable template definition with shared service patterns."""
    return {
        **SERVICE_TEMPLATES[template_id],
        "standard_patterns": STANDARD_PATTERNS,
    }


# Select the safest read-only template based on HTTP method and selection semantics.
def choose_template(method: str, selection_logic: str | None) -> str:
    """Choose a supported read-only template for the current single-file request model."""
    if method.strip().upper() == "POST":
        return "post_controlled_update"

    selection = selection_logic or ""
    predicates = re.findall(
        r"(?:^|\bWITH\s+)(@ID|[A-Z][A-Z0-9_.-]*)\s*=",
        selection,
        flags=re.IGNORECASE,
    )
    if len(predicates) == 1 and predicates[0].casefold() == "@id":
        return "single_record_get"
    return "filter_get"


# Run conservative lexical validation to block mutation and unsafe dynamic selection patterns.
def validate_read_only_source(
    source: str,
    required_parameters: list[str],
    output_fields: list[str],
    date_fields: list[str] | None = None,
    output_attributes: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Run conservative lexical checks; this is not a UniVerse compiler."""
    executable_lines = [
        line
        for line in source.splitlines()
        if line.strip() and not line.lstrip().startswith(("*", "!"))
    ]
    executable = "\n".join(executable_lines)
    findings: list[dict[str, str]] = []

    prohibited_operations = re.compile(
        r"\b(?:WRITEU?|WRITEV|MATWRITE|DELETE|CLEARFILE|WEOF|READU|CALL|CHAIN)\b",
        flags=re.IGNORECASE,
    )
    dynamic_execute = re.compile(
        r"\bEXECUTE\s+(?!SELECT\.COMMAND\b)",
        flags=re.IGNORECASE,
    )
    mutation_lines = []
    for line in executable_lines:
        code = re.sub(r'"(?:""|[^"])*"|\'(?:\'\'|[^\'])*\'', " ", line)
        if prohibited_operations.search(code) or dynamic_execute.search(code):
            mutation_lines.append(line.strip())
    if mutation_lines:
        findings.append({
            "severity": "error",
            "check": "read_only_operations",
            "message": "Generated read-only source contains a write, lock, delete, or external-call statement.",
        })
    else:
        findings.append({
            "severity": "passed",
            "check": "read_only_operations",
            "message": "No recognized write, lock, delete, or external-call statements were found.",
        })

    dynamic_selection = re.search(
        r"\bSELECT\.COMMAND\s*=\s*SELECT\.COMMAND[^\r\n]*QUERY\.VALUE",
        executable,
        re.IGNORECASE,
    )
    if dynamic_selection:
        selection_build = dynamic_selection.start()
        validation_positions = [
            match.start()
            for match in re.finditer(
                r"\bVERIFY\s*\(\s*QUERY\.VALUE\s*,\s*\"[^\"]+\"",
                executable,
                re.IGNORECASE,
            )
        ]
        assignment_positions = [
            match.start()
            for match in re.finditer(
                r"\bQUERY\.VALUE\s*=\s*TRIM\s*\(",
                executable,
                re.IGNORECASE,
            )
        ]
        validated_before_use = any(
            assignment < validation < selection_build
            for assignment in assignment_positions
            for validation in validation_positions
        )
        findings.append({
            "severity": "passed" if validated_before_use else "error",
            "check": "selection_input_safety",
            "message": (
                "A trimmed query value is verified against a character allowlist before selection construction."
                if validated_before_use
                else "Dynamic SELECT construction was found without a confirmed allowlist check before use."
            ),
        })

    checks = {
        "file_open_error_handling": bool(re.search(r"\bOPEN\b[^\r\n]*\bELSE\b", executable, re.IGNORECASE)),
        "record_read_error_handling": bool(re.search(r"\bREAD\b[^\r\n]*\bELSE\b", executable, re.IGNORECASE)),
        "json_escaping": (
            bool(re.search(r"\bESCAPE\.FIELD\b", executable, re.IGNORECASE))
            and bool(re.search(r"\bCHAR\s*\(\s*34\s*\)", executable, re.IGNORECASE))
            and bool(re.search(r"\bCHAR\s*\(\s*92\s*\)", executable, re.IGNORECASE))
        ),
        "file_close": bool(re.search(r"^\s*CLOSE\b", executable, re.IGNORECASE | re.MULTILINE)),
    }
    for check, passed in checks.items():
        findings.append({
            "severity": "passed" if passed else "review",
            "check": check,
            "message": (
                "Recognized in generated source."
                if passed else
                "Could not be confirmed by the conservative source scan; inspect and compile before use."
            ),
        })
    findings.append({
        "severity": "review",
        "check": "logging",
        "message": "Confirm and reuse the application's approved UniVerse logging pattern; none is asserted by this checker.",
    })
    findings.append({
        "severity": "review",
        "check": "business_logic_preservation",
        "message": "This source is newly generated; preservation of existing business logic cannot be proven by static checks.",
    })
    findings.append({
        "severity": "review",
        "check": "then_else_locked_semantics",
        "message": (
            "This read-only generator must not use record locks. Review THEN/ELSE semantics; update LOCKED behavior "
            "is applicable only to the gated update template."
        ),
    })

    for parameter in required_parameters:
        if not re.search(
            rf"\bTRIM\s*\(\s*{re.escape(parameter)}\s*\)\s*=\s*''",
            executable,
            re.IGNORECASE,
        ):
            findings.append({
                "severity": "review",
                "check": "required_input_validation",
                "message": f"Required-input validation for '{parameter}' was not confirmed.",
            })
    for field in output_fields:
        if not re.search(rf"\b{re.escape(field)}\b", executable, re.IGNORECASE):
            findings.append({
                "severity": "review",
                "check": "output_mapping",
                "message": f"Requested output field '{field}' was not found in generated source.",
            })

    if output_attributes:
        incorrect_attributes = [
            field
            for field, attribute in output_attributes.items()
            if (
                not re.search(r"\bRECORD\.ID\b", executable, re.IGNORECASE)
                if attribute == 0
                else not re.search(rf"\bREC\s*<\s*{attribute}\s*>", executable, re.IGNORECASE)
            )
        ]
        findings.append({
            "severity": "review" if incorrect_attributes else "passed",
            "check": "attribute_extraction",
            "message": (
                f"Attribute extraction could not be confirmed for: {', '.join(incorrect_attributes)}."
                if incorrect_attributes
                else "Requested physical dictionary attributes were found in source."
            ),
        })
    findings.append({
        "severity": "review",
        "check": "multivalue_handling",
        "message": "Dictionary metadata does not expose multivalue structure; verify attribute/value-position alignment.",
    })
    findings.append({
        "severity": "review",
        "check": "response_data_types",
        "message": "The current generator serializes extracted values as JSON strings; verify each field's external type and blank/null semantics.",
    })

    if date_fields:
        findings.append({
            "severity": "review",
            "check": "date_conversion",
            "message": (
                "Date fields are present. UniVerse date conversion and comparison behavior is not "
                "provable with this lexical checker; verify dictionary conversion codes and test boundaries."
            ),
        })
    else:
        findings.append({
            "severity": "review",
            "check": "date_conversion",
            "message": "Date conversion semantics were not proven by the lexical source scan.",
        })

    blocked = any(item["severity"] == "error" for item in findings)
    return {
        "status": "blocked" if blocked else "review_required",
        "compiler_validation": "not_run",
        "checks": findings,
        "limitations": [
            "This lexical check is not a UniVerse/UniBasic parser or compiler.",
            "THEN/ELSE/LOCKED semantics, multivalue alignment, JSON types, and business-logic preservation require source review and isolated runtime tests.",
        ],
        "prohibited_statements": mutation_lines,
    }
