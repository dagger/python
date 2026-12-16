"""OpenTelemetry SDK configuration for pytest instrumentation."""

import atexit
import logging
import os
import threading
from typing import Optional

from opentelemetry import context, propagate, trace
from opentelemetry.sdk import trace as sdktrace
from opentelemetry.sdk.resources import SERVICE_NAME, OTELResourceDetector, Resource
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

try:
    from opentelemetry.logs import Logger, get_logger_provider, set_logger_provider
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
except ModuleNotFoundError:
    from opentelemetry._logs import Logger, get_logger_provider, set_logger_provider
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

logger = logging.getLogger(__name__)

# Timeout for flushing spans/logs (in milliseconds)
FLUSH_TIMEOUT_MS = 30000

DEFAULT_SERVICE_NAME = "pytest"


def _set_env_if_unset(name: str, value: Optional[str]) -> None:
    """Set an environment variable if unset and value is known."""
    if name not in os.environ and value is not None:
        os.environ[name] = value


def _log_endpoint(endpoint: Optional[str]) -> Optional[str]:
    """Derive the OTLP logs endpoint from a trace-specific endpoint."""
    if not endpoint:
        return None

    normalized = endpoint.rstrip("/")
    suffix = "/v1/traces"
    if not normalized.endswith(suffix):
        return None

    return f"{normalized[: -len(suffix)]}/v1/logs"


def _resource() -> Resource:
    """The resource for spans and logs, named pytest unless the environment names it."""
    # Resource.create lets its argument override the environment, so the
    # environment's attributes are merged back on top.
    return Resource.create({SERVICE_NAME: DEFAULT_SERVICE_NAME}).merge(
        OTELResourceDetector().detect()
    )


def _protocol(endpoint: str, signal: str) -> str:
    """The OTLP protocol for a signal: the environment's choice, else the endpoint's scheme."""
    return (
        os.environ.get(f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL")
        or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL")
        or ("http/protobuf" if endpoint.startswith(("http://", "https://")) else "grpc")
    )


_GRPC_MISSING = (
    "OTLP over gRPC needs the opentelemetry-exporter-otlp-proto-grpc package. "
    "Install it, or use an http:// endpoint with %s=http/protobuf. "
    "%s will not be exported."
)
_UNSUPPORTED = "OTLP protocol %r is not supported, sending http/protobuf instead."


def _get_otlp_exporter() -> Optional[SpanExporter]:
    """Get OTLP span exporter if configured."""
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
    )
    if not endpoint:
        return None

    protocol = _protocol(endpoint, "TRACES")
    if protocol == "grpc":
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter as GrpcSpanExporter,
            )
        except ImportError:
            logger.warning(_GRPC_MISSING, "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "Spans")
            return None
        return GrpcSpanExporter()

    if protocol != "http/protobuf":
        logger.warning(_UNSUPPORTED, protocol)
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter()


def _get_otlp_log_exporter():
    """Get OTLP log exporter if configured."""
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get(
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"
    )
    if not endpoint:
        return None

    protocol = _protocol(endpoint, "LOGS")
    if protocol == "grpc":
        try:
            try:
                from opentelemetry.exporter.otlp.proto.grpc.log_exporter import (
                    OTLPLogExporter as GrpcLogExporter,
                )
            except ModuleNotFoundError:
                from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
                    OTLPLogExporter as GrpcLogExporter,
                )
        except ImportError:
            logger.warning(_GRPC_MISSING, "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "Logs")
            return None
        return GrpcLogExporter()

    if protocol != "http/protobuf":
        logger.warning(_UNSUPPORTED, protocol)
    try:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    except ModuleNotFoundError:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

    return OTLPLogExporter()


class TelemetryConfig:
    """Singleton configuration for OpenTelemetry in pytest.

    Handles initialization of tracer and logger providers, and extraction
    of TRACEPARENT from environment for trace context propagation.

    Thread-safe: Uses a lock to protect initialization in concurrent scenarios.
    """

    _instance: Optional["TelemetryConfig"] = None
    _is_configured: bool = False
    _tracer_provider: Optional[sdktrace.TracerProvider] = None
    _logger_provider: Optional[LoggerProvider] = None
    _lock: threading.Lock = threading.Lock()

    def __new__(cls) -> "TelemetryConfig":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

    def configure(self) -> None:
        """Initialize OpenTelemetry SDK with parent context from TRACEPARENT."""
        with self._lock:
            if self._is_configured:
                return

            # Extract and attach parent context from TRACEPARENT env var
            self._attach_parent_context()

            # Set up environment defaults for insecure connections
            self._prepare_env()

            # Initialize tracer provider
            self._init_tracer()

            # Initialize logger provider
            self._init_logger()

            # Register atexit handler as safety net for abnormal exits
            atexit.register(self.shutdown)

            self._is_configured = True
            logger.debug("pytest-otel telemetry configured")

    def _prepare_env(self) -> None:
        """Prepare environment for OTLP configuration."""
        logs_endpoint = _log_endpoint(os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))
        if (
            logs_endpoint
            and not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            and "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in os.environ
        ):
            os.environ["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = logs_endpoint
            # Logs then go where traces go, so only then do they take the traces
            # protocol; otherwise it would override the generic one for logs.
            _set_env_if_unset(
                "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
                os.environ.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"),
            )

        # Auto-configure insecure flag for http:// endpoints
        endpoint_vars = [
            ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_INSECURE"),
            ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_INSECURE"),
            ("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_INSECURE"),
        ]
        for endpoint_var, insecure_var in endpoint_vars:
            endpoint = os.environ.get(endpoint_var, "")
            if endpoint.startswith("http://"):
                os.environ.setdefault(insecure_var, "true")

    def _attach_parent_context(self) -> None:
        """Extract TRACEPARENT from environment and attach to current context."""
        traceparent = os.environ.get("TRACEPARENT")
        if not traceparent:
            logger.debug("No TRACEPARENT found in environment")
            return

        logger.debug("Found TRACEPARENT: %s", traceparent)

        # Check if we already have a valid span context
        current_span = trace.get_current_span()
        if current_span.get_span_context().is_valid:
            logger.debug("Valid span context already exists, skipping TRACEPARENT extraction")
            return

        # Extract and attach the parent context
        ctx = propagate.extract({"traceparent": traceparent})
        context.attach(ctx)
        logger.debug("Attached parent context from TRACEPARENT")

    def _init_tracer(self) -> None:
        """Initialize the tracer provider with OTLP exporter."""
        self._tracer_provider = sdktrace.TracerProvider(resource=_resource())

        exporter = _get_otlp_exporter()
        if exporter:
            processor = BatchSpanProcessor(exporter)
            self._tracer_provider.add_span_processor(processor)
            logger.debug("Added OTLP span exporter")

        trace.set_tracer_provider(self._tracer_provider)

    def _init_logger(self) -> None:
        """Initialize the logger provider with OTLP exporter."""
        self._logger_provider = LoggerProvider(resource=_resource())

        exporter = _get_otlp_log_exporter()
        if exporter:
            processor = BatchLogRecordProcessor(exporter)
            self._logger_provider.add_log_record_processor(processor)
            logger.debug("Added OTLP log exporter")

        set_logger_provider(self._logger_provider)

    def get_tracer(self) -> trace.Tracer:
        """Get a tracer for pytest instrumentation."""
        self.configure()
        return trace.get_tracer("io.dagger.pytest", __import__("dagger_pytest_otel").__version__)

    def get_logger(self) -> Logger:
        """Get a logger for pytest instrumentation."""
        self.configure()
        if self._logger_provider:
            return self._logger_provider.get_logger("io.dagger.pytest")
        return get_logger_provider().get_logger("io.dagger.pytest")

    def shutdown(self) -> None:
        """Flush and shutdown providers.

        Uses a timeout to ensure spans are exported even on abnormal exit.
        """
        with self._lock:
            if self._tracer_provider:
                try:
                    # Force flush with timeout to ensure spans are exported
                    self._tracer_provider.force_flush(timeout_millis=FLUSH_TIMEOUT_MS)
                except Exception as e:
                    logger.warning("Error flushing tracer: %s", e)
                try:
                    self._tracer_provider.shutdown()
                except Exception as e:
                    logger.warning("Error shutting down tracer: %s", e)
                self._tracer_provider = None
                logger.debug("Tracer provider shut down")

            if self._logger_provider:
                try:
                    self._logger_provider.force_flush(timeout_millis=FLUSH_TIMEOUT_MS)
                except Exception as e:
                    logger.warning("Error flushing logger: %s", e)
                try:
                    self._logger_provider.shutdown()
                except Exception as e:
                    logger.warning("Error shutting down logger: %s", e)
                self._logger_provider = None
                logger.debug("Logger provider shut down")

            self._is_configured = False


# Global singleton instance
_config = TelemetryConfig()


def configure() -> None:
    """Configure OpenTelemetry for pytest."""
    _config.configure()


def get_tracer() -> trace.Tracer:
    """Get a tracer for pytest instrumentation."""
    return _config.get_tracer()


def get_logger() -> Logger:
    """Get a logger for pytest instrumentation."""
    return _config.get_logger()


def shutdown() -> None:
    """Shutdown OpenTelemetry providers."""
    _config.shutdown()
