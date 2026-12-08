import os
import uuid
from unittest.mock import MagicMock

import pytest

from api.ask import (
    FALLBACK_MESSAGE,
    NO_CLOSING_TEXT_MESSAGE,
    _tool_get_fare_records,
    _tool_get_index,
    answer_question,
)

pytestmark = pytest.mark.skipif(
    "DATABASE_URL" not in os.environ, reason="DATABASE_URL not set in this environment"
)


def _function_call_response(name, args):
    response = MagicMock()
    part = MagicMock()
    part.function_call = MagicMock(name=name, args=args)
    part.function_call.name = name
    part.function_call.args = args
    response.candidates = [MagicMock(content=MagicMock(parts=[part]))]
    return response


def _text_response(text):
    response = MagicMock()
    part = MagicMock()
    part.function_call = None
    part.text = text
    response.candidates = [MagicMock(content=MagicMock(parts=[part]))]
    return response


def test_grounding_gate_rejects_a_first_response_that_is_not_a_tool_call():
    # This is the single most important test in this file: it proves the
    # enforcement is a real code gate, not a prompt instruction the model
    # could ignore.
    client = MagicMock()
    client.models.generate_content.return_value = _text_response(
        "Fares on DEL-BOM average Rs 8000."
    )

    result = answer_question("What's the fare on DEL-BOM?", [], conn=MagicMock(), client=client)

    assert result["answer"] == FALLBACK_MESSAGE
    assert result["tool_calls"] == []


def test_answers_using_the_real_tool_result_after_one_tool_call():
    client = MagicMock()
    client.models.generate_content.side_effect = [
        _function_call_response("get_metadata", {}),
        _text_response("The index uses 3 routes: DEL-BOM, DEL-BLR, BOM-BLR."),
    ]

    result = answer_question("What routes are in the index?", [], conn=MagicMock(), client=client)

    assert result["answer"] == "The index uses 3 routes: DEL-BOM, DEL-BLR, BOM-BLR."
    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["name"] == "get_metadata"


def test_falls_back_to_a_real_message_when_gemini_ends_with_blank_text_after_a_tool_call():
    # Regression: Gemini can end a turn with function_call=None and text=""
    # (no closing remark) right after a real tool call. Previously this
    # returned {"answer": "", "tool_calls": [...]} -- real data, but an
    # answer the UI rendered as nothing, looking like a raw JSON dump.
    client = MagicMock()
    client.models.generate_content.side_effect = [
        _function_call_response("get_metadata", {}),
        _text_response(""),
    ]

    result = answer_question("What routes are in the index?", [], conn=MagicMock(), client=client)

    assert result["answer"] == NO_CLOSING_TEXT_MESSAGE
    assert len(result["tool_calls"]) == 1


def test_supports_multiple_tool_calls_in_one_turn():
    client = MagicMock()
    client.models.generate_content.side_effect = [
        _function_call_response("get_index", {"frequency": "daily"}),
        _function_call_response("get_metadata", {}),
        _text_response("Here's the index and how it's computed."),
    ]

    result = answer_question("Explain the current index", [], conn=MagicMock(), client=client)

    assert result["answer"] == "Here's the index and how it's computed."
    assert [call["name"] for call in result["tool_calls"]] == ["get_index", "get_metadata"]


def test_gives_up_after_max_tool_rounds_without_a_final_answer():
    from api.ask import MAX_TOOL_ROUNDS

    client = MagicMock()
    client.models.generate_content.side_effect = [
        _function_call_response("get_metadata", {}) for _ in range(MAX_TOOL_ROUNDS)
    ]

    result = answer_question("loop forever", [], conn=MagicMock(), client=client)

    assert result["answer"] == FALLBACK_MESSAGE
    assert len(result["tool_calls"]) == MAX_TOOL_ROUNDS


def test_execute_tool_reports_an_unknown_tool_name_instead_of_crashing():
    from api.ask import _execute_tool

    result = _execute_tool("delete_all_data", {}, conn=MagicMock())

    assert result == {"error": "Unknown tool: 'delete_all_data'"}


def test_tool_get_index_rejects_an_invalid_frequency():
    result = _tool_get_index({"frequency": "yearly"}, conn=MagicMock())

    assert "error" in result
    assert "yearly" in result["error"]


def test_tool_get_fare_records_rejects_an_invalid_route():
    result = _tool_get_fare_records({"route": ["XXX-YYY"]}, conn=MagicMock())

    assert "error" in result
    assert "XXX-YYY" in result["error"]


def test_tool_get_index_returns_real_snapshot_data():
    # Self-contained: inserts its own index_points row and rolls back,
    # rather than depending on the shared dev DB already having real daily
    # snapshot data -- CI's fresh Postgres container doesn't, so relying on
    # ambient state here passed locally and failed in CI.
    from api.db import get_connection

    real_conn = get_connection()
    try:
        with real_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO index_points
                    (comparison_id, frequency, period, base_period, routes, simple_relative)
                VALUES (%s, 'daily', '2026-08-27', '2026-08-26', ARRAY['DEL-BOM'], 100.0)
                """,
                (uuid.uuid4().hex,),
            )

        result = _tool_get_index({"frequency": "daily"}, real_conn)
        assert "error" not in result
        assert "series" in result
    finally:
        real_conn.rollback()
        real_conn.close()


def test_tool_get_fare_records_returns_real_fare_data_for_a_valid_route():
    # Self-contained for the same reason as the index test above: without
    # its own inserted row, this passed locally against the shared dev DB's
    # real DEL-BOM data but would have silently passed in CI too on an
    # empty result ({"records": []} still satisfies "records" in result) --
    # not actually verifying "real fare data" as the test name claims.
    from api.db import get_connection

    real_conn = get_connection()
    try:
        with real_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO fare_quotes
                    (quote_id, origin, destination, carrier, source, travel_date, collected_at,
                     advance_window, status, run_id, is_outlier, source_quote_ids, total_fare)
                VALUES ('test-ask-quote-1', 'DEL', 'BOM', 'QP', 'akasaair', '2026-09-01',
                        '2026-08-27T10:00:00+00:00', 'T+1', 'available', 'run-test-ask',
                        false, ARRAY['test-ask-quote-1'], 7000)
                """
            )

        result = _tool_get_fare_records({"route": ["DEL-BOM"]}, real_conn)
        assert "error" not in result
        assert result["mean_total_fare"] is not None
        assert len(result["records"]) > 0
    finally:
        real_conn.rollback()
        real_conn.close()
