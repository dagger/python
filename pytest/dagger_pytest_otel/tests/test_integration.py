"""Exercise the installed pytest entry point and both OTLP HTTP exporters."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.logs.v1.logs_pb2 import SeverityNumber

pytest_plugins = ["pytester"]


@pytest.fixture
def exports(monkeypatch, no_otel_env, pytester):
    """Collect OTLP requests from a fresh pytest process with the plugin autoloaded."""
    spans = []
    logs = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/traces":
                for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                    for scope in resource.scope_spans:
                        spans.extend(scope.spans)
            elif self.path == "/v1/logs":
                for resource in ExportLogsServiceRequest.FromString(body).resource_logs:
                    for scope in resource.scope_logs:
                        logs.extend(scope.log_records)
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    monkeypatch.setenv("PYTHONWARNINGS", "error::DeprecationWarning")
    pytester.makeini("[pytest]\nfilterwarnings = error")
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield spans, logs
        finally:
            server.shutdown()
            thread.join()


def attributes(item):
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in item.attributes}


def test_logging_on_test_span(pytester, exports, monkeypatch):
    monkeypatch.delenv("TRACEPARENT", raising=False)
    pytester.makepyfile(
        test_example="""
        import logging
        from opentelemetry import trace

        def test_logs():
            logger = logging.getLogger("example")
            logger.setLevel(logging.DEBUG)
            for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
                logger.log(getattr(logging, level), "message %s", level)
            with trace.get_tracer("example").start_as_current_span("child"):
                logger.info("inside child")
    """
    )
    result = pytester.runpytest_subprocess(timeout=30)
    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)
    spans, logs = exports
    by_name = {span.name: span for span in spans}
    session = by_name["pytest session"]
    assert attributes(session)["test.suite.name"] == pytester.path.name
    assert attributes(session)["test.suite.run.status"] == "success"
    assert attributes(session)["dagger.io/ui.boundary"] is True

    test = by_name["test_logs"]
    assert test.trace_id and test.trace_id == session.trace_id
    assert test.span_id
    assert test.parent_span_id == session.span_id
    assert attributes(test)["test.case.name"] == "test_example.py::test_logs"
    assert attributes(test)["test.suite.name"] == "test_example.py"
    assert attributes(test)["test.case.result.status"] == "pass"
    assert attributes(test)["dagger.io/ui.boundary"] is True

    for level, severity, stream in [
        ("DEBUG", "DEBUG", 1),
        ("INFO", "INFO", 1),
        ("WARNING", "WARN", 2),
        ("ERROR", "ERROR", 2),
        ("CRITICAL", "FATAL", 2),
    ]:
        message = f"message {level}"
        (record,) = [log for log in logs if log.body.string_value == message + "\n"]
        assert record.trace_id == test.trace_id
        assert record.span_id == test.span_id
        assert SeverityNumber.Name(record.severity_number) == f"SEVERITY_NUMBER_{severity}"
        attrs = attributes(record)
        assert attrs["stdio.stream"] == stream
        assert attrs["log.logger"] == "example"
        assert attrs["log.level"] == level
        assert attrs["log.message"] == message
        assert any(
            event.name == f"log.{level.lower()}" and attributes(event)["log.message"] == message
            for event in test.events
        )

    child = by_name["child"]
    assert child.parent_span_id == test.span_id
    (record,) = [log for log in logs if log.body.string_value == "inside child\n"]
    assert record.trace_id == child.trace_id
    assert record.span_id == child.span_id
    assert any(event.name == "log.info" for event in child.events)


def test_output_with_incoming_parent(pytester, exports, with_traceparent):
    pytester.makepyfile(
        test_example="""
        import sys
        import pytest

        class TestOutput:
            def test_output(self):
                print("standard output")
                print("standard error", file=sys.stderr)

        def test_failure():
            pytest.fail("failure details")

        def test_skip():
            pytest.skip("needs database")
    """
    )
    result = pytester.runpytest_subprocess(timeout=30)
    result.assert_outcomes(passed=1, failed=1, skipped=1)
    spans, logs = exports
    by_name = {span.name: span for span in spans}
    assert set(by_name) == {"test_output", "test_failure", "test_skip"}
    assert attributes(by_name["test_output"])["test.suite.name"] == "test_example.py::TestOutput"
    _, trace_id, parent_id, _ = with_traceparent.split("-")
    for span in spans:
        assert span.trace_id.hex() == trace_id
        assert span.parent_span_id.hex() == parent_id

    for name, status, message, stream in [
        ("test_output", "pass", "standard output", 1),
        ("test_output", "pass", "standard error", 2),
        ("test_failure", "fail", "failure details", 2),
        ("test_skip", "skipped", "needs database", 1),
    ]:
        test = by_name[name]
        assert attributes(test)["test.case.result.status"] == status
        (record,) = [log for log in logs if message in log.body.string_value]
        assert attributes(record)["stdio.stream"] == stream
        assert record.trace_id == test.trace_id
        assert record.span_id == test.span_id
