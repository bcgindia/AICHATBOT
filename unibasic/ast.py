from dataclasses import dataclass, field
from typing import Any, Literal


ParseStatus = Literal["valid", "partially_parsed", "invalid"]
FactStatus = Literal["direct", "inferred", "unresolved", "invalid"]


@dataclass(frozen=True, slots=True)
class SourceLocation:
    line: int
    column: int
    end_line: int
    end_column: int


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    message: str
    severity: str
    location: SourceLocation


@dataclass(frozen=True, slots=True)
class Token:
    kind: str
    text: str
    location: SourceLocation


@dataclass(slots=True)
class Expression:
    kind: str
    location: SourceLocation
    value: str | None = None
    children: list["Expression"] = field(default_factory=list)


@dataclass(slots=True)
class Statement:
    kind: str
    location: SourceLocation
    raw: str
    attributes: dict[str, Any] = field(default_factory=dict)
    expression: Expression | None = None
    children: list["Statement"] = field(default_factory=list)
    alternate: list["Statement"] = field(default_factory=list)


@dataclass(slots=True)
class Program:
    name: str | None
    program_type: str
    parameters: list[str]
    location: SourceLocation
    header_source: str = ""
    body: list[Statement] = field(default_factory=list)


@dataclass(slots=True)
class ParseResult:
    program: Program
    diagnostics: list[Diagnostic]
    tokens: list[Token]

    @property
    def status(self) -> ParseStatus:
        if any(diagnostic.severity == "error" for diagnostic in self.diagnostics):
            return "invalid"
        if self.diagnostics:
            return "partially_parsed"
        return "valid"


@dataclass(frozen=True, slots=True)
class SemanticFact:
    kind: str
    value: str
    evidence: str
    location: SourceLocation
    status: FactStatus = "direct"
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SemanticModel:
    program_name: str | None
    program_type: str
    inputs: list[SemanticFact] = field(default_factory=list)
    files: list[SemanticFact] = field(default_factory=list)
    operations: list[SemanticFact] = field(default_factory=list)
    selections: list[SemanticFact] = field(default_factory=list)
    outputs: list[SemanticFact] = field(default_factory=list)
    calls: list[SemanticFact] = field(default_factory=list)
    error_handling: list[SemanticFact] = field(default_factory=list)
    validations: list[SemanticFact] = field(default_factory=list)
    includes: list[SemanticFact] = field(default_factory=list)
    equates: list[SemanticFact] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    parse_status: ParseStatus = "valid"
    unresolved_facts: list[SemanticFact] = field(default_factory=list)
    invalid_facts: list[SemanticFact] = field(default_factory=list)
