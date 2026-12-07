from pathlib import Path

from unibasic import analyze, lex, parse_source


FIXTURES = Path(__file__).parent / "fixtures" / "unibasic"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _walk(statements):
    for statement in statements:
        yield statement
        yield from _walk(statement.children)
        yield from _walk(statement.alternate)


def test_lexer_preserves_locations_comments_directives_and_continuations():
    source = (
        "START: IF VALUE = 1 AND\n"
        "    NEXT.VALUE = 2 THEN\n"
        "    TEXT = \"quoted \"\"value\"\"\"\n"
        "* comment line\n"
        "$INCLUDE COMMON.DEFS\n"
    )
    tokens, diagnostics = lex(source)
    significant = [token for token in tokens if token.kind not in {"newline", "eof"}]

    assert significant[0].kind == "label"
    assert significant[0].text == "START"
    assert any(token.kind == "string" and token.text == '"quoted ""value"""' for token in significant)
    assert any(token.kind == "comment" for token in significant)
    assert any(token.text.upper() == "$INCLUDE" for token in significant)
    assert not diagnostics
    assert all(token.location.line > 0 and token.location.column > 0 for token in significant)


def test_parser_builds_nested_control_flow_and_source_locations():
    result = parse_source(_fixture("workflow.bas"))
    assert result.status == "partially_parsed"
    assert result.program.name == "WORKFLOW"
    assert result.program.parameters == ["INPUT.VALUE", "OUTPUT.VALUE"]
    assert [statement.kind for statement in result.program.body] == [
        "file_operation", "loop", "file_operation", "call", "return",
    ]

    loop = result.program.body[1]
    assert loop.children[0].kind == "for"
    assert loop.children[0].attributes["start"] == "1"
    assert loop.children[0].attributes["limit"] == "3"
    assert loop.children[0].expression.kind == "for_range"
    case = next(node for node in _walk(loop.children) if node.kind == "case")
    assert [child.kind for child in case.children] == [
        "case_branch", "case_branch", "case_branch",
    ]
    assert any(node.kind == "if" for node in _walk(case.children))
    assert result.program.body[3].attributes["dynamic"] is True
    assert result.program.body[3].attributes["target"] == "@NEXT.PROGRAM"
    assert not [item for item in result.diagnostics if item.severity == "error"]
    assert all(statement.location.line > 0 for statement in _walk(result.program.body))
    model = analyze(result)
    assert model.parse_status == "partially_parsed"
    assert next(fact for fact in model.calls if fact.kind == "call").status == "unresolved"
    assert next(fact for fact in model.selections).status == "direct"


def test_semantic_facts_include_evidence_and_unverified_parameter_direction():
    parsed = parse_source(_fixture("customer_service.bas"))
    model = analyze(parsed)

    assert parsed.status == "valid"
    assert model.parse_status == "valid"
    assert model.program_name == "CUSTOMER.SVC"
    assert model.inputs[0].evidence.startswith("SUBROUTINE CUSTOMER.SVC")
    assert [fact.value for fact in model.inputs] == ["CUST.ID", "RESPONSE"]
    response = next(fact for fact in model.inputs if fact.value == "RESPONSE")
    assert response.details["direction"] == "unresolved; UniBasic parameter syntax does not declare direction"
    assert response.details["read_count"] == 1
    assert response.details["write_count"] == 1
    assert response.details["access"] == "read_write"
    assert response.details["usage_count"] == 2

    assert [(fact.value, fact.details["operation"]) for fact in model.files] == [
        ("CUSTOMER", "OPEN"),
        ("CUSTOMER", "READ"),
    ]
    assert [fact.value for fact in model.includes] == ["COMMON.DEFS"]
    assert [fact.value for fact in model.equates] == ["ACTIVE"]
    assert any(fact.kind == "dynamic_array_assignment" for fact in model.outputs)
    assert any(fact.kind == "return_value" for fact in model.outputs)
    assert any(fact.kind == "operation_error_branch" for fact in model.error_handling)
    assert all(fact.status in {"direct", "inferred", "unresolved", "invalid"} for fact in model.files + model.outputs)
    assert model.includes[0].status == "direct"
    assert model.includes[0].details["resolution"] == "unresolved"
    assert all(fact.evidence and fact.location.line > 0 for facts in (
        model.inputs, model.files, model.operations, model.outputs,
        model.includes, model.equates, model.error_handling,
    ) for fact in facts)


def test_malformed_and_unsupported_source_produces_diagnostics_without_fabrication():
    result = parse_source(_fixture("malformed.bas"))
    codes = {diagnostic.code for diagnostic in result.diagnostics}

    assert result.status == "invalid"
    assert "MISSING_EXPRESSION_OPERAND" in codes
    assert "UNTERMINATED_STRING" in codes
    assert "MALFORMED_OPEN_STATEMENT" in codes
    assert "UNSUPPORTED_STATEMENT" in codes
    assert "MISSING_IF_END" in codes
    assert any(statement.kind == "unsupported" for statement in result.program.body[0].children)
    model = analyze(result)
    assert model.parse_status == "invalid"
    assert not [fact for fact in model.files if fact.kind == "file_access"]
    assert any(fact.status == "invalid" and "MALFORMED_OPEN_STATEMENT" in fact.details["diagnostic_codes"]
               for fact in model.invalid_facts)
    assert any(fact.status == "unresolved" for fact in model.unresolved_facts)
    assert any(item.code == "MISSING_IF_END" and item.severity == "error" for item in result.diagnostics)


def test_large_source_is_parsed_as_statements_without_truncation():
    count = 3000
    source = "PROGRAM LARGE\n" + "".join(
        f"VALUE{index} = {index}\n" for index in range(count)
    )

    result = parse_source(source)

    assert len(result.program.body) == count
    assert result.program.body[-1].attributes["target"] == f"VALUE{count - 1}"
    assert not result.diagnostics


def test_select_predicate_is_retained_as_a_selection_fact():
    result = parse_source(
        'PROGRAM SELECTOR\nSELECT "CUSTOMER" WITH STATUS = "A" TO CUSTOMER.LIST\n'
    )
    model = analyze(result)

    assert len(model.selections) == 1
    assert model.selections[0].value == 'STATUS = "A"'
    assert model.selections[0].details["file"] == '"CUSTOMER"'
    assert model.selections[0].evidence.startswith("SELECT")


def test_readnext_preserves_result_consumption_evidence():
    result = parse_source(
        'SUBROUTINE CONSUME\n'
        'EXECUTE CMD\n'
        'LOOP\n'
        'READNEXT REC.ID FROM CUSTOMER.LIST ELSE EXIT\n'
        'READ CUSTOMER.REC FROM CUSTOMER.FILE, REC.ID ELSE RETURN\n'
        'REPEAT\n'
    )
    model = analyze(result)
    readnext_operations = [
        fact for fact in model.operations
        if fact.kind == "readnext"
    ]
    assert len(readnext_operations) == 1
    assert readnext_operations[0].details["result_consumption"] == "readnext"
    assert readnext_operations[0].details["handle"] == "CUSTOMER.LIST"


def test_dynamic_array_commas_do_not_split_call_arguments():
    result = parse_source("PROGRAM CALLER\nCALL PROCESS(REC<1,2>, OUTPUT)\n")

    call = result.program.body[0]
    assert call.attributes["arguments"] == ["REC < 1 , 2 >", "OUTPUT"]


def test_parser_supports_universe_substring_references():
    result = parse_source(
        "PROGRAM ESCAPE\n"
        "ONE.CHAR = FIELD.VALUE[CHAR.NO, 1]\n"
    )

    assert result.status == "valid"
    expression = result.program.body[0].expression
    assert expression.kind == "substring_reference"
    assert [child.value for child in expression.children] == [
        "FIELD.VALUE",
        "CHAR.NO",
        "1",
    ]


def test_parser_rejects_malformed_substring_references():
    for expression, diagnostic_code in (
        ("FIELD.VALUE[CHAR.NO", "UNCLOSED_SUBSTRING_REFERENCE"),
        ("FIELD.VALUE[CHAR.NO]", "MALFORMED_SUBSTRING_REFERENCE"),
        ("FIELD.VALUE[CHAR.NO,]", "MALFORMED_SUBSTRING_REFERENCE"),
    ):
        result = parse_source(f"PROGRAM ESCAPE\nONE.CHAR = {expression}\n")

        assert result.status == "invalid"
        assert diagnostic_code in {item.code for item in result.diagnostics}


def test_substring_assignment_preserves_parameter_write_evidence():
    parsed = parse_source(
        "SUBROUTINE UPDATE(TEXT)\n"
        "TEXT[1, 1] = \"X\"\n"
    )
    model = analyze(parsed)
    text_parameter = next(fact for fact in model.inputs if fact.value == "TEXT")

    assert parsed.status == "valid"
    assert text_parameter.details["read_count"] == 0
    assert text_parameter.details["write_count"] == 1
    assert text_parameter.details["access"] == "write"


def test_comment_during_continuation_is_reported_as_a_boundary():
    _, diagnostics = lex("VALUE = 1 +\n* separator\nVALUE = 2\n")

    assert [item.code for item in diagnostics] == ["COMMENT_INTERRUPTS_CONTINUATION"]


def test_file_mutation_syntax_is_analyzed_as_source_not_executed():
    result = parse_source(
        'PROGRAM FILES\n'
        'OPEN "ORDERS" TO ORDER.F\n'
        'READ REC FROM ORDER.F, ID ELSE RETURN\n'
        'WRITE REC ON ORDER.F, ID ELSE RETURN\n'
        'DELETE ORDER.F, ID ELSE RETURN\n'
        'CLEARFILE "TEMP"\n'
        'CLOSE ORDER.F\n'
    )
    model = analyze(result)

    assert [statement.attributes["operation"] for statement in result.program.body] == [
        "OPEN", "READ", "WRITE", "DELETE", "CLEARFILE", "CLOSE",
    ]
    assert [fact.value for fact in model.files] == [
        "ORDERS", "ORDERS", "ORDERS", "ORDERS", "TEMP", "ORDERS",
    ]
    assert any(fact.kind == "record_write" for fact in model.outputs)
    assert any(fact.kind == "destructive_file_operation" for fact in model.operations)


def test_malformed_open_does_not_confirm_a_file_access():
    parsed = parse_source('PROGRAM P\nOPEN "CUSTOMER TO CUSTOMER.F\n')
    model = analyze(parsed)

    assert parsed.status == "invalid"
    assert {item.code for item in parsed.diagnostics} >= {
        "UNTERMINATED_STRING",
        "MALFORMED_OPEN_STATEMENT",
    }
    assert model.files == []
    assert model.operations == []
    assert len(model.invalid_facts) == 1
    assert model.invalid_facts[0].status == "invalid"
    assert model.invalid_facts[0].evidence == 'OPEN "CUSTOMER TO CUSTOMER.F'


def test_parameter_reads_writes_and_dynamic_array_index_usage_are_counted_once():
    parsed = parse_source(
        "SUBROUTINE USE(A, B, C)\n"
        "A = A + B\n"
        "IF A = B THEN\n"
        "    REC<A> = (B + C)\n"
        "END\n"
        "RETURN A\n"
    )
    model = analyze(parsed)
    parameters = {fact.value: fact.details for fact in model.inputs}

    assert parameters["A"]["read_count"] == 4
    assert parameters["A"]["write_count"] == 1
    assert parameters["A"]["usage_count"] == 5
    assert parameters["A"]["access"] == "read_write"
    assert parameters["B"]["read_count"] == 3
    assert parameters["B"]["write_count"] == 0
    assert parameters["B"]["access"] == "read"
    assert parameters["C"]["read_count"] == 1
    assert parameters["C"]["write_count"] == 0
    assert [(use["line"], use["mode"]) for use in parameters["A"]["uses"]] == [
        (2, "write"),
        (2, "read"),
        (3, "read"),
        (4, "read"),
        (6, "read"),
    ]


def test_valid_constructs_remain_recoverable_in_invalid_source():
    parsed = parse_source(
        'PROGRAM MIXED\n'
        'OPEN "GOOD" TO GOOD.F\n'
        'OPEN "BAD TO BAD.F\n'
        'RETURN GOOD.F\n'
    )
    model = analyze(parsed)

    assert model.parse_status == "invalid"
    assert [(fact.value, fact.status) for fact in model.files] == [("GOOD", "direct")]
    assert any(fact.kind == "return_value" and fact.status == "direct" for fact in model.outputs)
    assert any(fact.status == "invalid" and "BAD TO BAD.F" in fact.value for fact in model.invalid_facts)
