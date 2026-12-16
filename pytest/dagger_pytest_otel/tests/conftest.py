"""Test configuration for dagger-pytest-otel tests."""

import os
from typing import Generator

import pytest


@pytest.fixture
def reset_telemetry(monkeypatch) -> Generator[None, None, None]:
    """Isolate the plugin without replacing the SDK's write-once global providers."""
    import logging

    from opentelemetry import context, trace

    from dagger_pytest_otel import config
    from dagger_pytest_otel.logging_handler import OtelLogHandler

    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    monkeypatch.setattr(config, "set_logger_provider", lambda provider: None)
    monkeypatch.setattr(config.TelemetryConfig, "_instance", None)
    monkeypatch.setattr(config, "_config", config.TelemetryConfig())

    token = context.attach(context.Context())
    yield
    context.detach(token)
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler, OtelLogHandler):
            root.removeHandler(handler)
    config.shutdown()


@pytest.fixture
def mock_otlp_exporters(monkeypatch) -> None:
    """Keep configuration tests local, with no exporters to flush at exit."""
    from dagger_pytest_otel import config

    monkeypatch.setattr(config, "_get_otlp_exporter", lambda: None)
    monkeypatch.setattr(config, "_get_otlp_log_exporter", lambda: None)
    monkeypatch.setattr(config.atexit, "register", lambda func: None)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", raising=False)


@pytest.fixture
def no_otel_env(monkeypatch) -> Generator[None, None, None]:
    """Clear all OTEL_* environment variables.

    Use this when you want to test behavior with no OTLP configuration.
    """
    # Clear OTEL environment variables
    for var in list(os.environ.keys()):
        if var.startswith("OTEL_"):
            monkeypatch.delenv(var, raising=False)

    yield


@pytest.fixture
def with_traceparent(monkeypatch) -> Generator[str, None, None]:
    """Set a valid TRACEPARENT environment variable.

    Returns the traceparent value for use in assertions.
    """
    traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    monkeypatch.setenv("TRACEPARENT", traceparent)
    yield traceparent
