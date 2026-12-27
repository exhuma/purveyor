"""
Spans for OpenTelemetry. They cost next to nothing if nobody collects them.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace


@contextmanager
def span(
    name: str,
    attributes: Mapping[str, str | int] | None = None,
) -> Iterator[trace.Span]:
    """
    Run the enclosed code in a span. An exception marks it as failed.
    """
    with trace.get_tracer("purveyor").start_as_current_span(
        name,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as error:
            # Not the message: it may contain values from the database.
            current.set_status(trace.StatusCode.ERROR)
            current.set_attribute("error.type", type(error).__name__)
            raise
