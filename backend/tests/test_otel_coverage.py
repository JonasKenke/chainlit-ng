import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import chainlit.otel as otel
from chainlit.config import config


def test_validate_endpoint_rejects_insecure_and_credentialed_urls():
    otel._validate_endpoint("http://localhost:4318/v1/traces")
    for value in (
        "",
        "ftp://collector.invalid/v1/traces",
        "http://user:pass@collector.invalid/v1/traces",
        "https://collector.invalid/v1/traces?token=x",
        "https://collector.invalid/v1/traces#fragment",
        "https://collector.invalid:bad/v1/traces",
    ):
        with pytest.raises(ValueError, match=r"invalid OTLP endpoint|Port could not"):
            otel._validate_endpoint(value)


def test_loggable_endpoint_and_insecure_warning(caplog):
    assert (
        otel._loggable_endpoint("https://user:secret@collector.invalid:4318/path?x=1")
        == "https://collector.invalid:4318"
    )
    assert otel._loggable_endpoint("not a url") == "the configured OTLP endpoint"

    with caplog.at_level(logging.WARNING):
        otel._warn_if_insecure("http://collector.invalid/v1/traces")
        otel._warn_if_insecure("https://collector.invalid/v1/traces")
    assert "plaintext http" in caplog.text


def test_endpoint_redaction_filter_masks_secrets():
    redaction_filter = otel._EndpointRedactionFilter(
        "https://collector.invalid/secret-path?token=abc123"
    )
    record = logging.LogRecord(
        "exporter", logging.WARNING, "", 0, "failed /secret-path token=abc123", (), None
    )
    assert redaction_filter.filter(record) is True
    assert "secret-path" not in record.getMessage()
    assert "[redacted]" in record.getMessage()


def test_queue_full_filter_suppresses_repeated_warnings():
    filter_ = otel._QueueFullFilter(window_seconds=60)
    record = logging.LogRecord(
        "exporter", logging.WARNING, "", 0, "Queue full", (), None
    )
    assert filter_.filter(record) is True
    assert filter_.filter(record) is False

    plain = logging.LogRecord("exporter", logging.WARNING, "", 0, "other", (), None)
    assert filter_.filter(plain) is True


def test_null_tracer_and_span_are_total():
    tracer = otel._NullTracer()
    with tracer.start_as_current_span("test") as span:
        assert span.get_span_context() is None
        assert span.is_recording() is False
        span.set_attribute("k", "v")
        span.add_event("event")


def test_env_helpers_and_tracer_selection(monkeypatch):
    monkeypatch.setenv("CHAINLIT_OTEL_MAX_SPANS", "not-a-number")
    assert otel._env_int("CHAINLIT_OTEL_MAX_SPANS", 200) == 200

    with (
        patch.object(otel, "_tracer", None),
        patch("opentelemetry.trace.NoOpTracerProvider") as provider_cls,
    ):
        provider_cls.return_value.get_tracer.return_value = "tracer"
        assert otel.get_tracer() == "tracer"


def test_end_turn_closes_open_spans_and_root():
    span = MagicMock()
    activation = MagicMock()
    handle = otel._StepHandle(span=span, activation=activation)
    root = MagicMock()
    turn = otel._Turn(
        root=root,
        trace_id=1,
        spans={"s1": handle},
        count=1,
        dropped=2,
        error_type=RuntimeError("boom"),
        cancelled=True,
    )
    with patch.object(otel, "_turn", SimpleNamespace(set=lambda _: None)):
        otel.end_turn(turn)
    span.end.assert_called_once()
    root.end.assert_called_once()
    activation.__exit__.assert_called_once()
    assert turn.spans == {}


def test_end_step_and_deactivate_are_total():
    span = MagicMock()
    activation = MagicMock()
    handle = otel._StepHandle(span=span, activation=activation)
    step = SimpleNamespace(_otel_span=handle, is_error=True)
    otel.end_step(step, RuntimeError("boom"))
    span.end.assert_called_once()
    activation.__exit__.assert_called_once()
    assert step._otel_span is None


def test_shutdown_without_provider_returns():
    with patch.object(otel, "_provider", None), patch.object(otel, "_tracer", None):
        assert otel.shutdown() is None


def test_init_short_circuits_when_disabled(monkeypatch):
    monkeypatch.setattr(config.features, "telemetry", None)
    with (
        patch.object(otel, "_initialized", False),
        patch.object(otel, "_failed", False),
    ):
        otel.init()
        assert otel._initialized is True
