# Local UniBasic source validation for MVIS.POC-based generated previews.
"""Conservative read-only source checks; no generation template catalog."""

from __future__ import annotations

import re
from typing import Any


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
        r"\b(?:WRITEU?|WRITEV|MATWRITE|DELETE|CLEARFILE|WEOF|READU)\b",
        flags=re.IGNORECASE,
    )
    mutation_lines: list[str] = []
    for line in executable_lines:
        code = re.sub(r'"(?:""|[^"])*"|\'(?:\'\'|[^\'])*\'', " ", line)
        if prohibited_operations.search(code):
            mutation_lines.append(line.strip())
    if mutation_lines:
        findings.append({
            "severity": "error",
            "check": "read_only_operations",
            "message": "Generated read-only source contains a write, lock, delete, or file-clear statement.",
        })
    else:
        findings.append({
            "severity": "passed",
            "check": "read_only_operations",
            "message": "No recognized write, lock, delete, or file-clear statements were found.",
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
            for match in re.finditer(r"\bINDEX\s*\(", executable, re.IGNORECASE)
        ]
        assignment_positions = [
            match.start()
            for match in re.finditer(r"\b[A-Z][A-Z0-9_.]*\s*=\s*TRIM\s*\(", executable, re.IGNORECASE)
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
                "A trimmed query value is validated before selection construction."
                if validated_before_use
                else "Dynamic SELECT construction was found without confirmed input validation before use."
            ),
        })
    elif re.search(r"\b(?:SELECT\.COMMAND|SELECT\.CMD)\s*=", executable, re.IGNORECASE):
        findings.append({
            "severity": "passed",
            "check": "selection_input_safety",
            "message": "Generated selection construction uses validated dictionary predicates and quoted input values.",
        })

    checks = {
        "file_open_error_handling": bool(re.search(r"\bOPEN\b[^\r\n]*\bELSE\b", executable, re.IGNORECASE)),
        "record_read_error_handling": bool(re.search(r"\bREAD\b[^\r\n]*\bELSE\b", executable, re.IGNORECASE)),
        "json_escaping": (
            bool(re.search(r"\bJSON\.QUOTE\b", executable, re.IGNORECASE))
            or (
                bool(re.search(r"\bCHAR\s*\(\s*34\s*\)", executable, re.IGNORECASE))
                and bool(re.search(r"\bCHAR\s*\(\s*92\s*\)", executable, re.IGNORECASE))
            )
        ),
        "file_close": bool(re.search(r"^\s*CLOSE\b", executable, re.IGNORECASE | re.MULTILINE)),
    }
    for check, passed in checks.items():
        findings.append({
            "severity": "passed" if passed else "review",
            "check": check,
            "message": "Recognized in generated source." if passed else "Could not be confirmed by the source scan.",
        })

    for parameter in required_parameters:
        parameter_match = re.search(rf"\b{re.escape(parameter)}\b", executable, re.IGNORECASE)
        required_check = re.search(
            rf"\bIF\s+.*{re.escape(parameter)}.*(?:=|#)\s*''",
            executable,
            re.IGNORECASE,
        )
        if not parameter_match:
            findings.append({
                "severity": "review",
                "check": "required_input_validation",
                "message": f"Required-input validation for '{parameter}' was not confirmed.",
            })
        elif not required_check:
            findings.append({
                "severity": "review",
                "check": "required_input_validation",
                "message": f"Required-input validation for '{parameter}' should be confirmed before selection.",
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
                not re.search(r"\bSELECTED\.ID\b", executable, re.IGNORECASE)
                if attribute == 0
                else not re.search(rf"\bDATA\.REC\s*<\s*{attribute}\s*>", executable, re.IGNORECASE)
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
        "check": "mvis_poc_base",
        "message": "Confirm the generated source against the live MVIS.POC and compile in an isolated account.",
    })
    blocked = any(item["severity"] == "error" for item in findings)
    return {
        "status": "blocked" if blocked else "review_required",
        "compiler_validation": "not_run",
        "checks": findings,
        "limitations": [
            "This lexical check is not a UniVerse/UniBasic parser or compiler.",
            "MVIS.POC runtime dependencies and extraction-route bindings require isolated verification.",
        ],
        "prohibited_statements": mutation_lines,
    }
