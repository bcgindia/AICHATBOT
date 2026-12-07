from dataclasses import dataclass
from typing import Iterable

from .ast import Diagnostic, Expression, ParseResult, Program, SourceLocation, Statement, Token
from .lexer import lex


_PRECEDENCE = {
    "OR": 1,
    "AND": 2,
    "=": 3,
    "==": 3,
    "#": 3,
    "<>": 3,
    "!=": 3,
    "<": 3,
    ">": 3,
    "<=": 3,
    ">=": 3,
    "=>": 3,
    "=<": 3,
    "EQ": 3,
    "NE": 3,
    "LT": 3,
    "LE": 3,
    "GT": 3,
    "GE": 3,
    "MATCHES": 3,
    "MATCHING": 3,
    "IS": 3,
    ":": 4,
    "&": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
    "MOD": 6,
    "%": 6,
    "^": 7,
    "**": 7,
}

_FILE_OPERATIONS = {
    "CLEARFILE", "CLOSE", "DELETE", "LOCK", "MATREAD", "MATWRITE", "OPEN",
    "READ", "READL", "READLIST", "READNEXT", "READU", "READV", "READVU",
    "RELEASE", "SELECT", "SSELECT", "UNLOCK", "WRITE", "WRITEU", "WRITEV",
}

_GENERIC_COMMANDS = {
    "ABORT", "ARG", "BEGIN", "CHANGE", "COMMON", "CONTINUE", "CONVERT", "CRT", "DATA",
    "DIM", "DIMENSION", "DISPLAY", "ECHO", "EXIT", "INPUT", "LOCATE", "MAT",
    "EXECUTE", "ON", "PAGE", "PARAM", "PERFORM", "PRINT", "READSEQ", "READT", "RETURN",
    "RETURNING", "SLEEP", "STATUS", "STOP", "THEN", "UNLOCK", "WRITESEQ",
    "WRITET",
}
_OPAQUE_COMMANDS = _GENERIC_COMMANDS - {
    "ARG", "CONTINUE", "CRT", "DISPLAY", "INPUT", "PARAM", "PRINT",
}

_CLAUSE_WORDS = {"ELSE", "LOCKED", "ON", "THEN"}


@dataclass(slots=True)
class _Line:
    tokens: list[Token]
    raw: str


def _upper(token: Token) -> str:
    return token.text.upper()


def _span(tokens: list[Token]) -> SourceLocation:
    first = tokens[0].location
    last = tokens[-1].location
    return SourceLocation(first.line, first.column, last.end_line, last.end_column)


def _text(tokens: Iterable[Token]) -> str:
    return " ".join(token.text for token in tokens).strip()


def _matching_close(tokens: list[Token], start: int, opening: str, closing: str) -> int | None:
    depth = 0
    for index in range(start, len(tokens)):
        text = tokens[index].text
        if text == opening:
            depth += 1
        elif text == closing:
            depth -= 1
            if depth == 0:
                return index
    return None


def _is_dynamic_array_open(tokens: list[Token], index: int) -> bool:
    if tokens[index].text != "<" or index == 0:
        return False
    previous = tokens[index - 1]
    if previous.kind not in {"identifier", "keyword"} and previous.text not in {")", "]"}:
        return False
    return _matching_close(tokens, index, "<", ">") is not None


def _split_commas(tokens: list[Token]) -> list[list[Token]]:
    parts: list[list[Token]] = []
    current: list[Token] = []
    depths = {"(": 0, "[": 0, "{": 0}
    closing = {")": "(", "]": "[", "}": "{"}
    angle_depth = 0
    for index, token in enumerate(tokens):
        if token.text in depths:
            depths[token.text] += 1
        elif token.text in closing:
            depths[closing[token.text]] = max(0, depths[closing[token.text]] - 1)
        elif token.text == "<" and (_is_dynamic_array_open(tokens, index) or angle_depth):
            angle_depth += 1
        elif token.text == ">" and angle_depth:
            angle_depth -= 1
        if token.text == "," and not any(depths.values()) and angle_depth == 0:
            parts.append(current)
            current = []
        else:
            current.append(token)
    if current or parts:
        parts.append(current)
    return parts


def _top_level_index(
    tokens: list[Token],
    values: set[str],
    start: int = 0,
) -> int | None:
    depths = {"(": 0, "[": 0, "{": 0}
    closing = {")": "(", "]": "[", "}": "{"}
    angle_depth = 0
    for index in range(start, len(tokens)):
        token = tokens[index]
        if not any(depths.values()) and angle_depth == 0 and _upper(token) in values:
            return index
        if token.text in depths:
            depths[token.text] += 1
        elif token.text in closing:
            depths[closing[token.text]] = max(0, depths[closing[token.text]] - 1)
        elif token.text == "<" and (_is_dynamic_array_open(tokens, index) or angle_depth):
            angle_depth += 1
        elif token.text == ">" and angle_depth:
            angle_depth -= 1
    return None


class _ExpressionParser:
    def __init__(self, tokens: list[Token], diagnostics: list[Diagnostic]):
        self.tokens = tokens
        self.diagnostics = diagnostics
        self.position = 0

    def parse(self) -> Expression | None:
        if not self.tokens:
            return None
        expression = self._parse_binary(0)
        if self.position < len(self.tokens):
            remaining = self.tokens[self.position:]
            self.diagnostics.append(Diagnostic(
                "UNSUPPORTED_EXPRESSION_TAIL",
                f"Expression tail was not parsed: {_text(remaining)}",
                "warning",
                _span(remaining),
            ))
            return Expression(
                "partial",
                _span(self.tokens),
                _text(remaining),
                [expression] if expression else [],
            )
        return expression

    def _parse_binary(self, minimum_precedence: int) -> Expression | None:
        left = self._parse_unary()
        while self.position < len(self.tokens):
            operator = _upper(self.tokens[self.position])
            precedence = _PRECEDENCE.get(operator)
            if precedence is None or precedence < minimum_precedence:
                break
            operator_token = self.tokens[self.position]
            self.position += 1
            right = self._parse_binary(precedence + (0 if operator in {"^", "**"} else 1))
            if right is None:
                self.diagnostics.append(Diagnostic(
                    "MISSING_EXPRESSION_OPERAND",
                    f"Operator {operator!r} has no right-hand operand.",
                    "error",
                    operator_token.location,
                ))
                return Expression("partial", operator_token.location, operator, [left] if left else [])
            location = SourceLocation(
                left.location.line if left else operator_token.location.line,
                left.location.column if left else operator_token.location.column,
                right.location.end_line,
                right.location.end_column,
            )
            left = Expression("binary", location, operator, [left, right] if left else [right])
        return left

    def _parse_unary(self) -> Expression | None:
        if self.position < len(self.tokens) and _upper(self.tokens[self.position]) in {"NOT", "+", "-"}:
            operator = self.tokens[self.position]
            self.position += 1
            operand = self._parse_unary()
            if operand is None:
                self.diagnostics.append(Diagnostic(
                    "MISSING_UNARY_OPERAND",
                    f"Unary operator {operator.text!r} has no operand.",
                    "error",
                    operator.location,
                ))
                return Expression("partial", operator.location, operator.text)
            return Expression(
                "unary",
                SourceLocation(
                    operator.location.line,
                    operator.location.column,
                    operand.location.end_line,
                    operand.location.end_column,
                ),
                operator.text.upper(),
                [operand],
            )
        return self._parse_primary()

    def _parse_primary(self) -> Expression | None:
        if self.position >= len(self.tokens):
            return None
        token = self.tokens[self.position]
        upper = _upper(token)
        if upper in {"THEN", "ELSE", "FROM", "TO", "WITH"}:
            self.diagnostics.append(Diagnostic(
                "MISSING_EXPRESSION_OPERAND",
                f"Expected an expression before {token.text!r}.",
                "error",
                token.location,
            ))
            return None

        if token.text == "(":
            close = _matching_close(self.tokens, self.position, "(", ")")
            if close is None:
                self.diagnostics.append(Diagnostic(
                    "UNCLOSED_PARENTHESIS",
                    "Parenthesized expression has no closing parenthesis.",
                    "error",
                    token.location,
                ))
                self.position += 1
                return Expression("partial", token.location, "(")
            inner_tokens = self.tokens[self.position + 1:close]
            self.position = close + 1
            inner = _ExpressionParser(inner_tokens, self.diagnostics).parse()
            return Expression(
                "group",
                SourceLocation(
                    token.location.line,
                    token.location.column,
                    self.tokens[close].location.end_line,
                    self.tokens[close].location.end_column,
                ),
                None,
                [inner] if inner else [],
            )

        if token.kind in {"number", "string"} or upper in {"TRUE", "FALSE", "NULL"}:
            self.position += 1
            kind = "literal" if token.kind in {"number", "string"} else "keyword_literal"
            expression = Expression(kind, token.location, token.text)
        elif token.kind in {"identifier", "keyword"}:
            self.position += 1
            expression = Expression("identifier", token.location, token.text)
            if self.position < len(self.tokens) and self.tokens[self.position].text == "(":
                close = _matching_close(self.tokens, self.position, "(", ")")
                if close is None:
                    self.diagnostics.append(Diagnostic(
                        "UNCLOSED_CALL",
                        "Function call has no closing parenthesis.",
                        "error",
                        self.tokens[self.position].location,
                    ))
                    return Expression("partial", token.location, token.text, [expression])
                arguments = [
                    parsed
                    for part in _split_commas(self.tokens[self.position + 1:close])
                    if (parsed := _ExpressionParser(part, self.diagnostics).parse()) is not None
                ]
                expression = Expression(
                    "call",
                    SourceLocation(
                        token.location.line,
                        token.location.column,
                        self.tokens[close].location.end_line,
                        self.tokens[close].location.end_column,
                    ),
                    token.text,
                    arguments,
                )
                self.position = close + 1
            if self.position < len(self.tokens) and self.tokens[self.position].text == "<":
                close = _matching_close(self.tokens, self.position, "<", ">")
                if close is not None and close > self.position + 1:
                    indices = [
                        parsed
                        for part in _split_commas(self.tokens[self.position + 1:close])
                        if (parsed := _ExpressionParser(part, self.diagnostics).parse()) is not None
                    ]
                    expression = Expression(
                        "dynamic_array_reference",
                        SourceLocation(
                            expression.location.line,
                            expression.location.column,
                            self.tokens[close].location.end_line,
                            self.tokens[close].location.end_column,
                        ),
                        token.text,
                        [expression, *indices],
                    )
                    self.position = close + 1
            if self.position < len(self.tokens) and self.tokens[self.position].text == "[":
                opening = self.tokens[self.position]
                close = _matching_close(self.tokens, self.position, "[", "]")
                if close is None:
                    self.diagnostics.append(Diagnostic(
                        "UNCLOSED_SUBSTRING_REFERENCE",
                        "Substring reference has no closing bracket.",
                        "error",
                        opening.location,
                    ))
                    return Expression("partial", token.location, token.text, [expression])
                parts = _split_commas(self.tokens[self.position + 1:close])
                self.position = close + 1
                if len(parts) != 2 or any(not part for part in parts):
                    self.diagnostics.append(Diagnostic(
                        "MALFORMED_SUBSTRING_REFERENCE",
                        "Substring reference requires a start position and a length.",
                        "error",
                        SourceLocation(
                            opening.location.line,
                            opening.location.column,
                            self.tokens[close].location.end_line,
                            self.tokens[close].location.end_column,
                        ),
                    ))
                    return Expression("partial", token.location, token.text, [expression])
                indices: list[Expression] = []
                for part in parts:
                    index = _ExpressionParser(part, self.diagnostics).parse()
                    if index is None:
                        self.diagnostics.append(Diagnostic(
                            "MISSING_SUBSTRING_OPERAND",
                            "Substring start position and length must be expressions.",
                            "error",
                            SourceLocation(
                                opening.location.line,
                                opening.location.column,
                                self.tokens[close].location.end_line,
                                self.tokens[close].location.end_column,
                            ),
                        ))
                        return Expression("partial", token.location, token.text, [expression])
                    indices.append(index)
                expression = Expression(
                    "substring_reference",
                    SourceLocation(
                        expression.location.line,
                        expression.location.column,
                        self.tokens[close].location.end_line,
                        self.tokens[close].location.end_column,
                    ),
                    token.text,
                    [expression, *indices],
                )
        else:
            self.diagnostics.append(Diagnostic(
                "EXPECTED_EXPRESSION",
                f"Token {token.text!r} cannot begin a supported expression.",
                "warning",
                token.location,
            ))
            self.position += 1
            return Expression("unknown", token.location, token.text)

        return expression


class UniBasicParser:
    def __init__(self, source: str):
        self.source = source
        self.source_lines = source.splitlines()
        self.tokens, lexer_diagnostics = lex(source)
        self.diagnostics = list(lexer_diagnostics)
        self.lines = self._group_lines(self.tokens)
        self.position = 0

    def parse(self) -> ParseResult:
        header_index = next(
            (
                index for index, line in enumerate(self.lines)
                if line.tokens and _upper(line.tokens[0]) in {"PROGRAM", "SUBROUTINE"}
            ),
            None,
        )
        if header_index is None:
            location = SourceLocation(1, 1, 1, 1)
            self.diagnostics.append(Diagnostic(
                "PROGRAM_HEADER_NOT_FOUND",
                "No PROGRAM or SUBROUTINE declaration was found; parsing remaining statements.",
                "warning",
                location,
            ))
            program = Program(None, "UNKNOWN", [], location)
        else:
            program = self._parse_header(self.lines[header_index])
            self.lines.pop(header_index)

        self.position = 0
        program.body, _ = self._parse_block(set())
        return ParseResult(program, self.diagnostics, self.tokens)

    def _group_lines(self, tokens: list[Token]) -> list[_Line]:
        grouped: list[_Line] = []
        current: list[Token] = []
        for token in tokens:
            if token.kind in {"newline", "eof"}:
                if current:
                    grouped.extend(self._split_line(current))
                    current = []
            else:
                current.append(token)
        if current:
            grouped.extend(self._split_line(current))
        return grouped

    def _split_line(self, tokens: list[Token]) -> list[_Line]:
        if tokens[0].kind == "comment":
            return [_Line(tokens, self._source_for(tokens))]
        prefix: list[_Line] = []
        if tokens[0].kind == "label":
            prefix.append(_Line([tokens[0]], self._source_for([tokens[0]])))
            tokens = tokens[1:]
            if not tokens:
                return prefix

        pieces: list[list[Token]] = []
        current: list[Token] = []
        depths = {"(": 0, "[": 0, "{": 0}
        matching = {")": "(", "]": "[", "}": "{"}
        for token in tokens:
            if token.text in depths:
                depths[token.text] += 1
            elif token.text in matching:
                depths[matching[token.text]] = max(0, depths[matching[token.text]] - 1)
            if token.text == ";" and not any(depths.values()):
                if current:
                    pieces.append(current)
                    current = []
            else:
                current.append(token)
        if current:
            pieces.append(current)
        return prefix + [
            _Line(piece, self._source_for(piece))
            for piece in pieces
            if piece
        ]

    def _source_for(self, tokens: list[Token]) -> str:
        if not tokens:
            return ""
        start = tokens[0].location.line
        end = tokens[-1].location.end_line
        return "\n".join(self.source_lines[start - 1:end])

    def _parse_header(self, line: _Line) -> Program:
        tokens = line.tokens
        program_type = _upper(tokens[0])
        if len(tokens) < 2:
            location = _span(tokens)
            self.diagnostics.append(Diagnostic(
                "MALFORMED_PROGRAM_HEADER",
                f"{program_type} declaration is missing a name.",
                "error",
                location,
            ))
            return Program(None, program_type, [], location)
        name = tokens[1].text
        parameters: list[str] = []
        if len(tokens) > 2 and tokens[2].text == "(":
            close = _matching_close(tokens, 2, "(", ")")
            if close is None:
                self.diagnostics.append(Diagnostic(
                    "UNCLOSED_PARAMETER_LIST",
                    "Program parameter list has no closing parenthesis.",
                    "error",
                    tokens[2].location,
                ))
                parameter_tokens = tokens[3:]
            else:
                parameter_tokens = tokens[3:close]
            for part in _split_commas(parameter_tokens):
                parameter = _text(part)
                if parameter:
                    parameters.append(parameter)
        elif len(tokens) > 2:
            self.diagnostics.append(Diagnostic(
                "UNSUPPORTED_PROGRAM_HEADER",
                "Trailing syntax in the program declaration was not interpreted.",
                "warning",
                _span(tokens[2:]),
            ))
        return Program(name, program_type, parameters, _span(tokens), line.raw)

    def _marker(self, line: _Line) -> str | None:
        if not line.tokens:
            return None
        first = _upper(line.tokens[0])
        second = _upper(line.tokens[1]) if len(line.tokens) > 1 else ""
        if first == "END" and second == "CASE":
            return "END CASE"
        if first == "END" and second == "ELSE":
            return "END ELSE"
        if first == "END":
            return "END"
        if first in {"ELSE", "REPEAT", "NEXT", "CASE"}:
            return first
        return None

    def _parse_block(self, stops: set[str]) -> tuple[list[Statement], str | None]:
        statements: list[Statement] = []
        while self.position < len(self.lines):
            line = self.lines[self.position]
            marker = self._marker(line)
            if marker in stops:
                return statements, marker
            self.position += 1
            parsed = self._parse_line(line)
            if parsed is not None:
                statements.append(parsed)
        return statements, None

    def _parse_line(self, line: _Line) -> Statement | None:
        tokens = line.tokens
        if not tokens:
            return None
        location = _span(tokens)
        if tokens[0].kind == "comment":
            return Statement("comment", location, line.raw, {"text": tokens[0].text})
        if tokens[0].kind == "label":
            return Statement("label", location, line.raw, {"name": tokens[0].text})

        keyword = _upper(tokens[0])
        if keyword in {"PROGRAM", "SUBROUTINE"}:
            self.diagnostics.append(Diagnostic(
                "MULTIPLE_PROGRAM_HEADERS",
                "Additional PROGRAM or SUBROUTINE declaration was not nested into the AST.",
                "warning",
                location,
            ))
            return Statement("program_declaration", location, line.raw, {"declaration": _text(tokens)})
        if keyword == "IF":
            return self._parse_if(line)
        if keyword == "LOOP":
            return self._parse_loop(line)
        if keyword == "FOR":
            return self._parse_for(line)
        if keyword == "BEGIN" and len(tokens) > 1 and _upper(tokens[1]) == "CASE":
            return self._parse_case(line)
        if keyword == "CASE":
            self.diagnostics.append(Diagnostic(
                "CASE_OUTSIDE_CASE_BLOCK",
                "CASE clause appears outside a supported BEGIN CASE block.",
                "warning",
                location,
            ))
            return Statement("case_clause", location, line.raw, {"condition": _text(tokens[1:])})
        if keyword == "INCLUDE" or keyword == "$INCLUDE":
            include_tokens = tokens[1:] if keyword == "INCLUDE" else tokens[1:]
            return Statement(
                "include",
                location,
                line.raw,
                {"path": _text(include_tokens), "literal": bool(include_tokens and include_tokens[0].kind == "string")},
            )
        if keyword == "EQUATE":
            return self._parse_equate(line)
        if keyword == "CALL":
            return self._parse_call(line)
        if keyword in {"GOSUB", "GOTO"}:
            target = _text(tokens[1:])
            if not target:
                self.diagnostics.append(Diagnostic(
                    "MISSING_BRANCH_TARGET",
                    f"{keyword} is missing its destination label.",
                    "error",
                    location,
                ))
            return Statement(keyword.casefold(), location, line.raw, {"target": target})
        if keyword in _FILE_OPERATIONS:
            return self._parse_file_operation(line)
        if keyword == "ON" and len(tokens) > 1 and _upper(tokens[1]) == "ERROR":
            return Statement(
                "on_error",
                location,
                line.raw,
                {"handler": _text(tokens[2:])},
            )
        if keyword in {"RETURN", "EXIT"}:
            expression = self._expression(tokens[1:])
            return Statement(keyword.casefold(), location, line.raw, expression=expression)
        if keyword in {"WHILE", "UNTIL"}:
            return Statement(
                keyword.casefold(),
                location,
                line.raw,
                expression=self._expression(tokens[1:]),
                attributes={"condition": _text(tokens[1:])},
            )

        assignment = _top_level_index(tokens, {"="})
        if assignment is not None and assignment > 0:
            left_tokens = tokens[:assignment]
            right_tokens = tokens[assignment + 1:]
            target_expression = self._expression(left_tokens)
            value_expression = self._expression(right_tokens)
            return Statement(
                "assignment",
                location,
                line.raw,
                {
                    "target": _text(left_tokens),
                    "value": _text(right_tokens),
                },
                value_expression,
                [
                    Statement(
                        "assignment_target",
                        _span(left_tokens),
                        _text(left_tokens),
                        {"target": _text(left_tokens)},
                        target_expression,
                    )
                ],
            )

        if keyword in _GENERIC_COMMANDS or keyword in {"END", "LOCKED"}:
            if keyword in _OPAQUE_COMMANDS:
                self.diagnostics.append(Diagnostic(
                    "OPAQUE_COMMAND",
                    f"{keyword} was recognized but its command-specific semantics were retained as source only.",
                    "warning",
                    location,
                ))
            return Statement(
                "command",
                location,
                line.raw,
                {"command": keyword, "operands": _text(tokens[1:])},
            )

        self.diagnostics.append(Diagnostic(
            "UNSUPPORTED_STATEMENT",
            f"Statement beginning with {tokens[0].text!r} was retained as unsupported source.",
            "warning",
            location,
        ))
        return Statement("unsupported", location, line.raw, {"tokens": _text(tokens)})

    def _parse_if(self, line: _Line) -> Statement:
        tokens = line.tokens
        location = _span(tokens)
        then_index = _top_level_index(tokens, {"THEN"}, 1)
        if then_index is None:
            self.diagnostics.append(Diagnostic(
                "IF_WITHOUT_THEN",
                "IF statement has no THEN clause.",
                "error",
                location,
            ))
            return Statement("if", location, line.raw, {"condition": _text(tokens[1:])})

        condition_tokens = tokens[1:then_index]
        condition = self._expression(condition_tokens)
        tail = tokens[then_index + 1:]
        node = Statement(
            "if",
            location,
            line.raw,
            {"condition": _text(condition_tokens)},
            condition,
        )
        if tail:
            else_index = _top_level_index(tail, {"ELSE"})
            then_tokens = tail[:else_index] if else_index is not None else tail
            else_tokens = tail[else_index + 1:] if else_index is not None else []
            if then_tokens:
                then_statement = self._parse_line(_Line(then_tokens, _text(then_tokens)))
                if then_statement:
                    node.children.append(then_statement)
            if else_tokens:
                else_statement = self._parse_line(_Line(else_tokens, _text(else_tokens)))
                if else_statement:
                    node.alternate.append(else_statement)
            return node

        node.children, marker = self._parse_block({"ELSE", "END ELSE", "END"})
        if marker in {"ELSE", "END ELSE"}:
            self.position += 1
            node.alternate, marker = self._parse_block({"END"})
        if marker == "END":
            self.position += 1
        else:
            self.diagnostics.append(Diagnostic(
                "MISSING_IF_END",
                "Block IF has no matching END.",
                "error",
                location,
            ))
        return node

    def _parse_loop(self, line: _Line) -> Statement:
        tokens = line.tokens
        location = _span(tokens)
        condition_index = _top_level_index(tokens, {"WHILE", "UNTIL"}, 1)
        condition_tokens = tokens[condition_index + 1:] if condition_index is not None else []
        if condition_tokens and _upper(condition_tokens[-1]) == "DO":
            condition_tokens = condition_tokens[:-1]
        condition = self._expression(condition_tokens) if condition_index is not None else None
        node = Statement(
            "loop",
            location,
            line.raw,
            {
                "condition_kind": _upper(tokens[condition_index]) if condition_index is not None else None,
                "condition": _text(condition_tokens) if condition_index is not None else None,
            },
            condition,
        )
        node.children, marker = self._parse_block({"REPEAT", "END"})
        if marker:
            self.position += 1
        else:
            self.diagnostics.append(Diagnostic(
                "MISSING_LOOP_END",
                "LOOP block has no matching REPEAT or END.",
                "error",
                location,
            ))
        return node

    def _parse_for(self, line: _Line) -> Statement:
        tokens = line.tokens
        location = _span(tokens)
        equal_index = _top_level_index(tokens, {"="}, 1)
        to_index = _top_level_index(tokens, {"TO"}, equal_index + 1) if equal_index is not None else None
        by_index = _top_level_index(tokens, {"BY"}, to_index + 1) if to_index is not None else None
        name = _text(tokens[1:equal_index]) if equal_index is not None else tokens[1].text if len(tokens) > 1 else None
        start_tokens = tokens[equal_index + 1:to_index] if equal_index is not None and to_index is not None else []
        limit_tokens = (
            tokens[to_index + 1:by_index] if by_index is not None
            else tokens[to_index + 1:] if to_index is not None
            else []
        )
        step_tokens = tokens[by_index + 1:] if by_index is not None else []
        range_children = [
            expression
            for expression in (
                self._expression(start_tokens),
                self._expression(limit_tokens),
                self._expression(step_tokens) if step_tokens else None,
            )
            if expression is not None
        ]
        range_expression = (
            Expression("for_range", location, None, range_children)
            if to_index is not None else None
        )
        if to_index is None:
            self.diagnostics.append(Diagnostic(
                "UNSUPPORTED_FOR_HEADER",
                "FOR header was retained but its iteration range was not recognized.",
                "warning",
                location,
            ))
        node = Statement(
            "for",
            location,
            line.raw,
            {
                "variable": name,
                "header": _text(tokens[1:]),
                "start": _text(start_tokens),
                "limit": _text(limit_tokens),
                "step": _text(step_tokens) if step_tokens else None,
            },
            range_expression,
        )
        node.children, marker = self._parse_block({"NEXT", "END"})
        if marker:
            self.position += 1
        else:
            self.diagnostics.append(Diagnostic(
                "MISSING_FOR_END",
                "FOR block has no matching NEXT or END.",
                "error",
                location,
            ))
        return node

    def _parse_case(self, line: _Line) -> Statement:
        location = _span(line.tokens)
        node = Statement("case", location, line.raw)
        closed = False
        while self.position < len(self.lines):
            current = self.lines[self.position]
            marker = self._marker(current)
            if marker == "END CASE":
                self.position += 1
                closed = True
                break
            if marker == "CASE":
                case_line = current
                condition = self._expression(case_line.tokens[1:])
                branch = Statement(
                    "case_branch",
                    _span(case_line.tokens),
                    case_line.raw,
                    {"condition": _text(case_line.tokens[1:])},
                    condition,
                )
                self.position += 1
                branch.children, _ = self._parse_block({"CASE", "END CASE"})
                node.children.append(branch)
                continue
            preamble = self._parse_line(current)
            if preamble:
                node.children.append(preamble)
            self.position += 1

        if not closed:
            self.diagnostics.append(Diagnostic(
                "MISSING_CASE_END",
                "BEGIN CASE block has no matching END CASE.",
                "error",
                location,
            ))
        return node

    def _parse_equate(self, line: _Line) -> Statement:
        tokens = line.tokens
        to_index = _top_level_index(tokens, {"TO"}, 1)
        if to_index is None or to_index < 2:
            self.diagnostics.append(Diagnostic(
                "MALFORMED_EQUATE",
                "EQUATE requires a name and a TO expression.",
                "warning",
                _span(tokens),
            ))
            return Statement("equate", _span(tokens), line.raw, {"name": _text(tokens[1:])})
        value_tokens = tokens[to_index + 1:]
        return Statement(
            "equate",
            _span(tokens),
            line.raw,
            {"name": _text(tokens[1:to_index]), "value": _text(value_tokens)},
            self._expression(value_tokens),
        )

    def _parse_call(self, line: _Line) -> Statement:
        tokens = line.tokens
        location = _span(tokens)
        index = 1
        if index < len(tokens) and _upper(tokens[index]) in {"@SUBROUTINE", "SUBROUTINE"}:
            index += 1
        if index >= len(tokens):
            self.diagnostics.append(Diagnostic(
                "CALL_WITHOUT_TARGET",
                "CALL statement has no target.",
                "error",
                location,
            ))
            return Statement("call", location, line.raw)

        target = tokens[index].text
        dynamic = target.startswith("@")
        index += 1
        arguments: list[str] = []
        if index < len(tokens) and tokens[index].text == "(":
            close = _matching_close(tokens, index, "(", ")")
            if close is None:
                self.diagnostics.append(Diagnostic(
                    "UNCLOSED_CALL_ARGUMENTS",
                    "CALL argument list has no closing parenthesis.",
                    "warning",
                    tokens[index].location,
                ))
                argument_tokens = tokens[index + 1:]
            else:
                argument_tokens = tokens[index + 1:close]
                index = close + 1
            arguments = [_text(part) for part in _split_commas(argument_tokens) if part]
        returning_index = _top_level_index(tokens, {"RETURNING"}, index)
        returning = _text(tokens[returning_index + 1:]) if returning_index is not None else None
        if dynamic:
            self.diagnostics.append(Diagnostic(
                "DYNAMIC_CALL_TARGET",
                "CALL target is dynamic and cannot be resolved statically.",
                "warning",
                tokens[index - 1].location,
            ))
        return Statement(
            "call",
            location,
            line.raw,
            {
                "target": target,
                "dynamic": dynamic,
                "arguments": arguments,
                "returning": returning,
            },
        )

    def _parse_file_operation(self, line: _Line) -> Statement:
        tokens = line.tokens
        operation = _upper(tokens[0])
        location = _span(tokens)
        rest = tokens[1:]
        attributes: dict[str, object] = {"operation": operation}

        if operation == "OPEN":
            dictionary = bool(rest and _upper(rest[0]) == "DICT")
            if dictionary:
                rest = rest[1:]
            to_index = _top_level_index(rest, {"TO"})
            file_tokens = rest[:to_index] if to_index is not None else rest
            handle_end = _top_level_index(rest, {"THEN", "ELSE", "ON"}, (to_index + 1) if to_index is not None else 0)
            handle_tokens = (
                rest[to_index + 1:handle_end]
                if to_index is not None and handle_end is not None
                else rest[to_index + 1:]
                if to_index is not None
                else []
            )
            attributes.update({
                "dictionary": dictionary,
                "file": _text(file_tokens),
                "handle": _text(handle_tokens),
                "clauses": _text(rest[handle_end:]) if handle_end is not None else "",
            })
            valid_open = bool(file_tokens and to_index is not None and handle_tokens)
            attributes["syntax_valid"] = valid_open
            if not valid_open:
                self.diagnostics.append(Diagnostic(
                    "MALFORMED_OPEN_STATEMENT",
                    "OPEN requires a file operand, TO, and a file handle.",
                    "error",
                    location,
                ))
        elif operation == "READNEXT":
            rest_clause = rest
            from_index = _top_level_index(rest_clause, {"FROM"})
            target_tokens = rest_clause[:from_index] if from_index is not None else rest_clause
            handle_tail = rest_clause[from_index + 1:] if from_index is not None else []
            clause_index = _top_level_index(handle_tail, _CLAUSE_WORDS)
            attributes.update({
                "target": _text(target_tokens),
                "handle": _text(handle_tail[:clause_index]) if clause_index is not None else _text(handle_tail),
                "key": None,
                "clauses": _text(handle_tail[clause_index:]) if clause_index is not None else "",
                "result_consumption": "readnext",
            })
        elif operation in {"READ", "READU", "READV", "READVU", "READL", "MATREAD"}:
            from_index = _top_level_index(rest, {"FROM"})
            target_tokens = rest[:from_index] if from_index is not None else rest
            source_tail = rest[from_index + 1:] if from_index is not None else []
            source_clause = _top_level_index(source_tail, _CLAUSE_WORDS)
            operation_tokens = source_tail[:source_clause] if source_clause is not None else source_tail
            comma = _top_level_index(operation_tokens, {","})
            handle_tokens = operation_tokens[:comma] if comma is not None else operation_tokens
            key_tokens = operation_tokens[comma + 1:] if comma is not None else []
            clause_index = _top_level_index(key_tokens, _CLAUSE_WORDS)
            attributes.update({
                "target": _text(target_tokens),
                "handle": _text(handle_tokens),
                "key": _text(key_tokens[:clause_index]) if clause_index is not None else _text(key_tokens),
                "clauses": (
                    _text(source_tail[source_clause:])
                    if source_clause is not None
                    else _text(key_tokens[clause_index:]) if clause_index is not None
                    else ""
                ),
            })
        elif operation in {"WRITE", "WRITEU", "WRITEV", "MATWRITE"}:
            on_index = _top_level_index(rest, {"ON"})
            record_tokens = rest[:on_index] if on_index is not None else rest
            destination = rest[on_index + 1:] if on_index is not None else []
            destination_clause = _top_level_index(destination, _CLAUSE_WORDS)
            destination_tokens = destination[:destination_clause] if destination_clause is not None else destination
            comma = _top_level_index(destination_tokens, {","})
            handle_tokens = destination_tokens[:comma] if comma is not None else destination_tokens
            key_tokens = destination_tokens[comma + 1:] if comma is not None else []
            attributes.update({
                "record": _text(record_tokens),
                "handle": _text(handle_tokens),
                "key": _text(key_tokens),
                "clauses": _text(destination[destination_clause:]) if destination_clause is not None else "",
            })
        elif operation in {"SELECT", "SSELECT"}:
            with_index = _top_level_index(rest, {"WITH"})
            to_index = _top_level_index(rest, {"TO"})
            boundaries = [index for index in (with_index, to_index) if index is not None]
            file_end = min(boundaries) if boundaries else len(rest)
            selection_end = None
            if with_index is not None:
                selection_end = _top_level_index(rest, _CLAUSE_WORDS | {"TO"}, with_index + 1)
            attributes.update({
                "file": _text(rest[:file_end]),
                "select_list": (
                    _text(rest[to_index + 1:with_index])
                    if to_index is not None and with_index is not None and to_index < with_index
                    else _text(rest[to_index + 1:]) if to_index is not None and with_index is None
                    else None
                ),
                "selection": _text(rest[with_index + 1:selection_end]) if with_index is not None and selection_end is not None else _text(rest[with_index + 1:]) if with_index is not None else None,
                "select_list_after_selection": _text(rest[selection_end + 1:]) if selection_end is not None and _upper(rest[selection_end]) == "TO" else None,
                "clauses": _text(rest[selection_end:]) if selection_end is not None and _upper(rest[selection_end]) in _CLAUSE_WORDS else "",
            })
        elif operation in {"DELETE"}:
            comma = _top_level_index(rest, {","})
            handle_tokens = rest[:comma] if comma is not None else rest
            destination = rest[comma + 1:] if comma is not None else []
            clause_index = _top_level_index(destination, _CLAUSE_WORDS)
            attributes["handle"] = _text(handle_tokens)
            if len(handle_tokens) == 1 and handle_tokens[0].kind == "string":
                attributes["file"] = _text(handle_tokens)
            attributes.update({
                "key": _text(destination[:clause_index]) if clause_index is not None else _text(destination) if comma is not None else None,
                "clauses": _text(destination[clause_index:]) if clause_index is not None else "",
            })
        elif operation == "CLEARFILE":
            attributes["file"] = _text(rest)
        elif operation in {"CLOSE", "LOCK", "RELEASE", "UNLOCK"}:
            attributes["handle"] = _text(rest)
        else:
            attributes["operands"] = _text(rest)

        file_name = attributes.get("file")
        if isinstance(file_name, str) and len(file_name) >= 2 and file_name[0] in {"'", '"'}:
            if file_name[-1] == file_name[0]:
                attributes["file_literal"] = file_name[1:-1].replace(file_name[0] * 2, file_name[0])
        return Statement("file_operation", location, line.raw, attributes)

    def _expression(self, tokens: list[Token]) -> Expression | None:
        return _ExpressionParser(tokens, self.diagnostics).parse()


def parse_source(source: str) -> ParseResult:
    return UniBasicParser(source).parse()
