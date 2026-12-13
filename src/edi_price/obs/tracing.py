"""Tracing (OpenTelemetry). Off unless configured, so tests and evals pay nothing.

- OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318  -> spans go to Tempo (docker compose --profile tracing)
- EDI_TRACE_FILE=traces.jsonl                        -> spans are appended to a file, one JSON object per line;
                                                        `edi-price-traces` reports p50 / p95 per step

Spans carry ids, counts, tokens, cost, status and timings. Never prompts, document text, prices or e-mail
addresses: a trace store is not a place for customer data.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

_lock = threading.Lock()
_configured: str | None = None
tracer = trace.get_tracer("edi_price")


class JsonlExporter(SpanExporter):
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            for s in spans:
                f.write(json.dumps({
                    "name": s.name, "trace_id": f"{s.context.trace_id:032x}", "span_id": f"{s.context.span_id:016x}",
                    "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                    "service": s.resource.attributes.get("service.name"),
                    "start_ns": s.start_time, "duration_ms": round((s.end_time - s.start_time) / 1e6, 3),
                    "status": s.status.status_code.name, "attributes": dict(s.attributes or {}),
                }) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


def setup_tracing(service: str) -> str | None:
    """Install a tracer provider once per process. Returns where spans go, or None when tracing is off."""
    global _configured
    with _lock:
        if _configured is not None:
            return _configured
        endpoint, path = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"), os.environ.get("EDI_TRACE_FILE")
        if not endpoint and not path:
            _configured = ""
            return None
        provider = TracerProvider(resource=Resource.create({"service.name": service}))
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
                endpoint=endpoint.rstrip("/") + "/v1/traces")))
        if path:
            provider.add_span_processor(SimpleSpanProcessor(JsonlExporter(Path(path))))
        trace.set_tracer_provider(provider)
        import atexit
        atexit.register(provider.shutdown)          # flush batched spans when a command finishes
        _configured = endpoint or path
        return _configured


@contextmanager
def span(name: str, attributes: dict | None = None) -> Iterator[trace.Span]:
    """A span around a step; exceptions are recorded on it and re-raised."""
    with tracer.start_as_current_span(name, attributes={k: v for k, v in (attributes or {}).items()
                                                        if v is not None}) as s:
        yield s


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def percentile(values: list[float], p: float) -> float:
    v = sorted(values)
    if not v:
        return 0.0
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def latency_report(path: Path) -> dict:
    by: dict[str, list[float]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            s = json.loads(line)
            agent = s.get("attributes", {}).get("agent")
            name = f"{s['name']} ({agent})" if agent and s["name"] == "agent.run" else s["name"]
            by.setdefault(name, []).append(s["duration_ms"])
    return {name: {"count": len(v), "p50_ms": round(percentile(v, 0.5), 1), "p95_ms": round(percentile(v, 0.95), 1),
                   "max_ms": round(max(v), 1)} for name, v in sorted(by.items())}


def main() -> None:
    ap = argparse.ArgumentParser(description="p50 / p95 per step from a trace file (EDI_TRACE_FILE).")
    ap.add_argument("--file", type=Path, default=Path(os.environ.get("EDI_TRACE_FILE", "traces.jsonl")))
    ap.add_argument("--target-seconds", type=float, default=60.0, help="p95 target for case.analyze")
    a = ap.parse_args()
    rep = latency_report(a.file)
    print(json.dumps(rep, indent=2))
    if "case.analyze" in rep:
        p95 = rep["case.analyze"]["p95_ms"] / 1000
        print(f"case.analyze p95 {p95:.2f} s against a {a.target_seconds:.0f} s target: "
              f"{'met' if p95 <= a.target_seconds else 'MISSED'}")
