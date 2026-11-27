import subprocess
import sys
import textwrap


def test_oversized_traceparent_is_rejected_without_quadratic_backtracking():
    """Guard GHSA-mf5v-w3w3-f6cg through the public propagator API."""
    script = textwrap.dedent(
        """
        from opentelemetry import trace
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        payload = (
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-"
            + " " * 80_000
            + "\\nx"
        )
        context = TraceContextTextMapPropagator().extract(
            {"traceparent": payload}
        )
        assert not trace.get_current_span(context).get_span_context().is_valid
        """
    )

    subprocess.run([sys.executable, "-c", script], check=True, timeout=5)
