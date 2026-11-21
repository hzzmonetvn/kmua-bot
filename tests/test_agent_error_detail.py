import pydantic_ai.exceptions
import pytest

from waku.plugins.agent.runner import _format_agent_error_detail


def test_detail_includes_class_message_and_body():
    exc = pydantic_ai.exceptions.ModelHTTPError(
        402,
        "cx/codex-auto-review",
        {"error": {"message": "You have exceeded your monthly quota"}},
    )
    detail = _format_agent_error_detail(exc)

    assert "ModelHTTPError" in detail
    assert "402" in detail
    assert "monthly quota" in detail
    assert detail.startswith("<pre>") and detail.endswith("</pre>")


def test_detail_walks_chained_cause():
    root = ConnectionRefusedError("connection refused on 20128")
    exc = RuntimeError("provider call failed")
    exc.__cause__ = root

    detail = _format_agent_error_detail(exc)

    assert "provider call failed" in detail
    assert "ConnectionRefusedError" in detail
    assert "20128" in detail


def test_detail_escapes_html():
    detail = _format_agent_error_detail(RuntimeError("<b>boom</b> & co"))

    assert "&lt;b&gt;boom&lt;/b&gt; &amp; co" in detail
    assert "<b>" not in detail


def test_detail_truncates_long_message():
    detail = _format_agent_error_detail(RuntimeError("x" * 10_000))

    assert "…(truncated)" in detail
    assert len(detail) < 4_000


def test_detail_survives_cause_cycle():
    first = RuntimeError("first")
    second = RuntimeError("second")
    first.__cause__ = second
    second.__context__ = first

    detail = _format_agent_error_detail(first)

    assert "first" in detail and "second" in detail


@pytest.mark.parametrize("status", [400, 402, 429, 500])
def test_detail_reports_every_status_code(status):
    exc = pydantic_ai.exceptions.ModelHTTPError(status, "m", {"error": "nope"})

    assert str(status) in _format_agent_error_detail(exc)
