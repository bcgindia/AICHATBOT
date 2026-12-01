import re

from .ast import Diagnostic, SourceLocation, Token


KEYWORDS = {
    "AND", "ARG", "BEGIN", "BY", "CALL", "CASE", "CLEARFILE", "CLOSE",
    "DELETE", "DICT", "DO", "ELSE", "END", "EQUATE", "EXECUTE", "EXIT",
    "FOR", "FROM", "GOSUB", "GOTO", "IF", "INCLUDE", "INPUT", "LOCK",
    "LOCKED", "LOOP", "MATREAD", "MATWRITE", "NEXT", "NOT", "ON", "OPEN",
    "OR", "PARAM", "PERFORM", "PROGRAM", "READ", "READL", "READLIST",
    "READNEXT", "READU", "READV", "READVU", "RELEASE", "REPEAT",
    "RETURN", "RETURNING", "SSELECT", "SELECT", "STATUS", "SUBROUTINE",
    "THEN", "TO", "UNLOCK", "UNTIL", "WHILE", "WITH", "WRITE", "WRITEU",
    "WRITEV",
}

_OPERATORS = (
    "<=", ">=", "<>", "!=", "**", "==", "=>", "=<",
    "=", "<", ">", "#", "+", "-", "*", "/", "^", "&", ":",
    "%", "!", "@", ",", "(", ")", "[", "]", "{", "}", ";",
)
_CONTINUATION_WORDS = {
    "AND", "BY", "FROM", "NOT", "ON", "OR", "TO", "WITH",
}
_CONTINUATION_OPERATORS = {
    "&", "*", "+", "-", "/", ":", "=", "^", "**",
}
_LABEL = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_.-]*):")
_REM_COMMENT = re.compile(r"^\s*REM(?:\s|$)", re.IGNORECASE)


def _location(line: int, start: int, end: int) -> SourceLocation:
    return SourceLocation(line, start + 1, line, end + 1)


def _word_kind(text: str) -> str:
    return "keyword" if text.upper() in KEYWORDS else "identifier"


def lex(source: str) -> tuple[list[Token], list[Diagnostic]]:
    """Tokenize source one physical line at a time while preserving source spans."""
    tokens: list[Token] = []
    diagnostics: list[Diagnostic] = []
    lines = source.splitlines()
    continued = False

    for line_number, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if stripped.startswith(("*", "!")) or _REM_COMMENT.match(line):
            start = len(line) - len(stripped)
            if continued:
                previous_line = lines[line_number - 2] if line_number > 1 else ""
                tokens.append(Token(
                    "newline",
                    "\n",
                    _location(line_number - 1, len(previous_line), len(previous_line)),
                ))
                diagnostics.append(Diagnostic(
                    "COMMENT_INTERRUPTS_CONTINUATION",
                    "A comment interrupted a continued statement; it is treated as a statement boundary.",
                    "warning",
                    _location(line_number, start, len(line)),
                ))
            tokens.append(Token("comment", line[start:], _location(line_number, start, len(line))))
            tokens.append(Token("newline", "\n", _location(line_number, len(line), len(line))))
            continued = False
            continue

        position = 0
        label = _LABEL.match(line)
        if label:
            label_start, label_end = label.span(2)
            tokens.append(Token("label", label.group(2), _location(line_number, label_start, label_end)))
            position = label.end()

        line_tokens: list[Token] = []
        explicit_continuation = False
        while position < len(line):
            char = line[position]
            if char.isspace():
                position += 1
                continue

            if line.startswith("...", position) and not line[position + 3:].strip():
                explicit_continuation = True
                break

            if char in {"'", '"'}:
                quote = char
                start = position
                position += 1
                closed = False
                while position < len(line):
                    if line[position] == quote:
                        if position + 1 < len(line) and line[position + 1] == quote:
                            position += 2
                            continue
                        position += 1
                        closed = True
                        break
                    position += 1
                text = line[start:position]
                line_tokens.append(Token("string", text, _location(line_number, start, position)))
                if not closed:
                    diagnostics.append(Diagnostic(
                        "UNTERMINATED_STRING",
                        "String literal reaches the end of the line without a closing quote.",
                        "error",
                        _location(line_number, start, len(line)),
                    ))
                continue

            if char.isdigit():
                start = position
                position += 1
                while position < len(line) and (
                    line[position].isdigit() or line[position] == "."
                ):
                    position += 1
                if position < len(line) and line[position] in "Ee":
                    exponent_start = position
                    position += 1
                    if position < len(line) and line[position] in "+-":
                        position += 1
                    digits_start = position
                    while position < len(line) and line[position].isdigit():
                        position += 1
                    if digits_start == position:
                        position = exponent_start
                line_tokens.append(Token(
                    "number",
                    line[start:position],
                    _location(line_number, start, position),
                ))
                continue

            if char.isalpha() or char == "_" or (
                char == "@" and position + 1 < len(line)
                and (line[position + 1].isalpha() or line[position + 1] == "_")
            ) or (
                char == "$" and position + 1 < len(line)
                and (line[position + 1].isalpha() or line[position + 1] == "_")
            ):
                start = position
                position += 1
                while position < len(line) and (
                    line[position].isalnum()
                    or line[position] in "_.$"
                ):
                    position += 1
                text = line[start:position]
                line_tokens.append(Token(
                    _word_kind(text),
                    text,
                    _location(line_number, start, position),
                ))
                continue

            operator = next(
                (item for item in _OPERATORS if line.startswith(item, position)),
                None,
            )
            if operator:
                start = position
                position += len(operator)
                line_tokens.append(Token(
                    "operator" if operator not in {",", "(", ")", "[", "]", "{", "}", ";"} else "punctuation",
                    operator,
                    _location(line_number, start, position),
                ))
                continue

            diagnostics.append(Diagnostic(
                "UNSUPPORTED_CHARACTER",
                f"Character {char!r} is not recognized by the lexer.",
                "warning",
                _location(line_number, position, position + 1),
            ))
            line_tokens.append(Token("unknown", char, _location(line_number, position, position + 1)))
            position += 1

        tokens.extend(line_tokens)
        last = line_tokens[-1] if line_tokens else None
        implicit_continuation = bool(
            last and (
                last.text in _CONTINUATION_OPERATORS
                or last.text.upper() in _CONTINUATION_WORDS
            )
        )
        continued = explicit_continuation or implicit_continuation
        if not continued:
            tokens.append(Token(
                "newline",
                "\n",
                _location(line_number, len(line), len(line)),
            ))

    if continued:
        last_line = max(1, len(lines))
        diagnostics.append(Diagnostic(
            "INCOMPLETE_CONTINUATION",
            "Source ends while a continued statement is still open.",
            "error",
            _location(last_line, len(lines[-1]) if lines else 0, len(lines[-1]) if lines else 0),
        ))
    eof_line = max(1, len(lines))
    eof_column = len(lines[-1]) if lines else 0
    tokens.append(Token("eof", "", _location(eof_line, eof_column, eof_column)))
    return tokens, diagnostics
