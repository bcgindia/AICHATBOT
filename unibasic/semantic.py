from __future__ import annotations

from typing import Iterator

from .ast import (
    Diagnostic,
    Expression,
    FactStatus,
    ParseResult,
    SemanticFact,
    SemanticModel,
    Statement,
    Token,
)


_WRITE_OPERATIONS = {"WRITE", "WRITEU", "WRITEV", "MATWRITE"}
_DELETE_OPERATIONS = {"DELETE", "CLEARFILE"}


def _walk(statements: list[Statement]) -> Iterator[Statement]:
    for statement in statements:
        yield statement
        yield from _walk(statement.children)
        yield from _walk(statement.alternate)


def _expressions(expression: Expression | None) -> Iterator[Expression]:
    if expression is None:
        return
    yield expression
    for child in expression.children:
        yield from _expressions(child)


def _fact(
    kind: str,
    value: str,
    statement: Statement,
    status: FactStatus = "direct",
    **details: object,
) -> SemanticFact:
    return SemanticFact(
        kind=kind,
        value=value,
        evidence=statement.raw,
        location=statement.location,
        status=status,
        details=details,
    )


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
        quote = value[0]
        return value[1:-1].replace(quote * 2, quote)
    return value


def _contains_token(statement: Statement, token: Token) -> bool:
    start = (statement.location.line, statement.location.column)
    end = (statement.location.end_line, statement.location.end_column)
    point = (token.location.line, token.location.column)
    return start <= point < end


def _statement_width(statement: Statement) -> int:
    location = statement.location
    return (location.end_line - location.line) * 1_000_000 + location.end_column - location.column


def _target_expression(statement: Statement) -> Expression | None:
    for child in statement.children:
        if child.kind == "assignment_target":
            return child.expression
    return None


def _assignment_base_location(statement: Statement) -> tuple[int, int] | None:
    target = _target_expression(statement)
    if target is None:
        return None
    base = target
    if target.kind in {"dynamic_array_reference", "substring_reference"} and target.children:
        base = target.children[0]
    if base.kind == "identifier":
        return base.location.line, base.location.column
    return None


def _statement_diagnostics(statement: Statement, diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    return [
        diagnostic
        for diagnostic in diagnostics
        if (
            (statement.location.line, statement.location.column)
            <= (diagnostic.location.line, diagnostic.location.column)
            <= (statement.location.end_line, statement.location.end_column)
        )
    ]


def _statement_errors(statement: Statement, diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    return [
        diagnostic
        for diagnostic in _statement_diagnostics(statement, diagnostics)
        if diagnostic.severity == "error"
    ]


def analyze(parse_result: ParseResult) -> SemanticModel:
    """Extract evidence-backed facts from a partial or complete UniBasic parse."""
    program = parse_result.program
    model = SemanticModel(
        program.name,
        program.program_type,
        parse_status=parse_result.status,
        diagnostics=list(parse_result.diagnostics),
    )
    statements = list(_walk(program.body))
    header_line = next(
        (
            token.location.line
            for token in parse_result.tokens
            if token.text.upper() in {"PROGRAM", "SUBROUTINE"}
            and program.location.line == token.location.line
        ),
        program.location.line,
    )
    header_evidence = program.header_source or " ".join(
        token.text
        for token in parse_result.tokens
        if token.kind not in {"newline", "eof"} and token.location.line == header_line
    )
    parameter_uses: dict[str, list[dict[str, object]]] = {
        parameter.casefold(): [] for parameter in program.parameters
    }
    source_statements = [
        statement
        for statement in statements
        if statement.kind != "assignment_target"
    ]
    for token in parse_result.tokens:
        if token.kind not in {"identifier", "keyword"}:
            continue
        parameter = token.text.casefold()
        if parameter not in parameter_uses:
            continue
        owners = [
            statement for statement in source_statements
            if _contains_token(statement, token)
        ]
        if not owners:
            continue
        owner = min(owners, key=_statement_width)
        mode = "read"
        if (
            owner.kind == "assignment"
            and _assignment_base_location(owner) == (token.location.line, token.location.column)
        ):
            mode = "write"
        parameter_uses[parameter].append({
            "line": token.location.line,
            "column": token.location.column,
            "mode": mode,
            "evidence": owner.raw,
        })

    for parameter in program.parameters:
        uses = parameter_uses[parameter.casefold()]
        read_count = sum(use["mode"] == "read" for use in uses)
        write_count = sum(use["mode"] == "write" for use in uses)
        access = (
            "read_write" if read_count and write_count
            else "read" if read_count
            else "write" if write_count
            else "unused"
        )
        model.inputs.append(SemanticFact(
            "parameter",
            parameter,
            header_evidence,
            program.location,
            "direct",
            {
                "declaration": True,
                "usage_count": len(uses),
                "read_count": read_count,
                "write_count": write_count,
                "access": access,
                "uses": uses,
                "direction": "unresolved; UniBasic parameter syntax does not declare direction",
            },
        ))

    file_handles: dict[str, set[str]] = {}
    file_handle_status: dict[str, str] = {}

    for statement in statements:
        if statement.kind == "assignment_target":
            continue
        errors = _statement_errors(statement, parse_result.diagnostics)
        if errors or (
            statement.kind == "file_operation"
            and statement.attributes.get("syntax_valid") is False
        ):
            diagnostics = _statement_diagnostics(statement, parse_result.diagnostics)
            model.invalid_facts.append(_fact(
                "invalid_construct",
                statement.raw,
                statement,
                "invalid",
                diagnostic_codes=[diagnostic.code for diagnostic in diagnostics],
            ))
            continue

        kind = statement.kind
        attributes = statement.attributes

        if kind == "unsupported":
            model.unresolved_facts.append(_fact(
                "unsupported_construct",
                str(attributes.get("tokens") or statement.raw),
                statement,
                "unresolved",
                reason="The statement was retained as source but not interpreted.",
            ))
            continue
        opaque_diagnostics = [
            diagnostic
            for diagnostic in _statement_diagnostics(statement, parse_result.diagnostics)
            if diagnostic.code == "OPAQUE_COMMAND"
        ]
        if opaque_diagnostics:
            model.unresolved_facts.append(_fact(
                "opaque_command",
                str(attributes.get("command") or statement.raw),
                statement,
                "unresolved",
                diagnostic_codes=[diagnostic.code for diagnostic in opaque_diagnostics],
            ))
            continue

        if kind == "file_operation":
            operation = str(attributes.get("operation") or "")
            handle = str(attributes.get("handle") or "").strip()
            if operation == "OPEN" and not errors:
                file_operand = str(attributes.get("file") or "").strip()
                literal = attributes.get("file_literal")
                if handle and (literal is not None or file_operand):
                    binding = str(literal) if literal is not None else file_operand
                    key = handle.casefold()
                    conditional = bool(
                        attributes.get("clauses")
                        or "THEN" in statement.raw.upper()
                        or "ELSE" in statement.raw.upper()
                    )
                    if conditional:
                        previous = file_handles.get(key, set())
                        file_handles[key] = previous | {binding}
                        file_handle_status[key] = (
                            "ambiguous"
                            if previous
                            else ("direct" if literal is not None else "inferred")
                        )
                    else:
                        file_handles[key] = {binding}
                        file_handle_status[key] = "direct" if literal is not None else "inferred"
            elif operation == "CLOSE" and handle:
                attributes["resolved_candidates"] = sorted(
                    file_handles.get(handle.casefold(), set()),
                    key=str.casefold,
                )
                file_handles.pop(handle.casefold(), None)
                file_handle_status.pop(handle.casefold(), None)

        if kind == "include":
            path = str(attributes.get("path") or "")
            model.includes.append(_fact(
                "include",
                _unquote(path),
                statement,
                "direct",
                literal=bool(attributes.get("literal")),
                resolution="unresolved",
            ))
        elif kind == "equate":
            model.equates.append(_fact(
                "equate",
                str(attributes.get("name") or ""),
                statement,
                "direct",
                equate_value=str(attributes.get("value") or ""),
            ))
        elif kind == "call":
            target = str(attributes.get("target") or "")
            model.calls.append(_fact(
                "call",
                target,
                statement,
                "unresolved" if attributes.get("dynamic") else "direct",
                dynamic=bool(attributes.get("dynamic")),
                arguments=list(attributes.get("arguments") or []),
                returning=attributes.get("returning"),
                target_resolution="unresolved",
            ))
        elif kind in {"gosub", "goto"}:
            model.calls.append(_fact(
                kind,
                str(attributes.get("target") or ""),
                statement,
                "direct",
                control_transfer=True,
            ))
        elif kind == "file_operation":
            operation = str(attributes.get("operation") or "")
            operand = str(attributes.get("file_literal") or attributes.get("file") or "")
            handle = str(attributes.get("handle") or "")
            resolved_file = operand
            status = "direct" if attributes.get("file_literal") else "inferred"
            candidates: list[str] = []
            if operation == "OPEN" and resolved_file:
                candidates = [resolved_file]
            elif attributes.get("resolved_candidates"):
                candidates = list(attributes.get("resolved_candidates") or [])
            elif handle:
                candidates = sorted(file_handles.get(handle.casefold(), set()), key=str.casefold)
                status = file_handle_status.get(handle.casefold(), "inferred")
                if len(candidates) == 1:
                    resolved_file = candidates[0]
                else:
                    resolved_file = ""
            model.operations.append(_fact(
                operation.casefold(),
                operation,
                statement,
                "direct",
                file=resolved_file or None,
                handle=handle or None,
                key=attributes.get("key"),
                dictionary=attributes.get("dictionary", False),
                candidate_files=candidates,
                resolution_status=("ambiguous" if len(candidates) > 1 else "resolved" if candidates else "unresolved"),
                result_consumption=attributes.get("result_consumption"),
            ))
            if resolved_file or candidates or handle:
                model.files.append(_fact(
                    "file_access",
                    resolved_file or (" / ".join(candidates) if candidates else ""),
                    statement,
                    "inferred" if len(candidates) > 1 else status,
                    operation=operation,
                    handle=handle or None,
                    dictionary=attributes.get("dictionary", False),
                    candidate_files=candidates,
                    resolution_status=("ambiguous" if len(candidates) > 1 else "resolved" if candidates else "unresolved"),
                ))
            selection = attributes.get("selection")
            if selection:
                model.selections.append(_fact(
                    "selection",
                    str(selection),
                    statement,
                    "direct",
                    file=attributes.get("file"),
                    select_list=attributes.get("select_list"),
                    select_list_after_selection=attributes.get("select_list_after_selection"),
                ))
            clauses = str(attributes.get("clauses") or "")
            if "ELSE" in clauses.upper() or "LOCKED" in clauses.upper():
                model.error_handling.append(_fact(
                    "operation_error_branch",
                    clauses,
                    statement,
                    "direct",
                    operation=operation,
                ))
            if operation in _WRITE_OPERATIONS:
                model.outputs.append(_fact(
                    "record_write",
                    str(attributes.get("record") or attributes.get("operands") or ""),
                    statement,
                    "direct",
                    file=resolved_file or None,
                ))
            if operation in _DELETE_OPERATIONS:
                model.operations.append(_fact(
                    "destructive_file_operation",
                    operation,
                    statement,
                    "direct",
                    file=resolved_file or None,
                    note="This is source behavior only; the analyzer does not execute it.",
                ))
        elif kind == "on_error":
            model.error_handling.append(_fact(
                "error_handler",
                str(attributes.get("handler") or ""),
                statement,
                "direct",
                target_resolution="unresolved",
            ))
        elif kind == "if":
            condition = str(attributes.get("condition") or "")
            declared = {
                parameter.casefold() for parameter in program.parameters
            }
            references = [
                expression.value
                for expression in _expressions(statement.expression)
                if expression.kind == "identifier" and expression.value
                and expression.value.casefold() in declared
            ]
            if references:
                model.validations.append(_fact(
                    "parameter_condition",
                    condition,
                    statement,
                    "inferred",
                    parameters=sorted(set(references), key=str.casefold),
                    intent="condition involving a declared parameter; business meaning unverified",
                ))
        elif kind == "assignment":
            target_expression = _target_expression(statement)
            target = str(attributes.get("target") or "")
            target_base = target_expression.value if target_expression else None
            parameter = next(
                (item for item in program.parameters if target_base and item.casefold() == target_base.casefold()),
                None,
            )
            if parameter:
                model.outputs.append(_fact(
                    "assigned_parameter",
                    parameter,
                    statement,
                    "inferred",
                    direction="inferred from assignment; parameter role is not declared",
                ))
            if target_expression and any(
                child.kind == "dynamic_array_reference"
                for child in _expressions(target_expression)
            ):
                model.outputs.append(_fact(
                    "dynamic_array_assignment",
                    target,
                    statement,
                    "direct",
                    assigned_value=attributes.get("value"),
                ))
        elif kind == "return":
            model.outputs.append(_fact(
                "return_value",
                str(attributes.get("value") or statement.raw.partition(" ")[2]),
                statement,
                "direct",
            ))
        elif kind == "command":
            command = str(attributes.get("command") or "")
            operands = str(attributes.get("operands") or "")
            if command in {"INPUT", "ARG", "PARAM"}:
                model.inputs.append(_fact(
                    "input_statement",
                    operands,
                    statement,
                    "direct",
                    command=command,
                ))
            elif command in {"CRT", "PRINT", "DISPLAY"}:
                model.outputs.append(_fact(
                    "console_output",
                    operands,
                    statement,
                    "direct",
                    command=command,
                ))

    return model
