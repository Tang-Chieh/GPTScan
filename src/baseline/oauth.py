"""Synchronous, bounded OAuth transport dedicated to rewording existing findings."""

import json
import threading
import time
from collections import Counter
from contextlib import nullcontext

import httpx

from .common import Invalid, reason, require
from .metrics import counters
from .reporting import INSTRUCTIONS, Rewrite

TERMINAL = {
    "usage_limit_reached",
    "turn_rate_limit_exceeded",
    "insufficient_quota",
    "OAuthCredentialError",
    "AuthenticationError",
}


class Body(httpx.SyncByteStream):
    def __init__(self, stream, telemetry):
        self.stream = stream
        self.telemetry = telemetry

    def __iter__(self):
        try:
            for chunk in self.stream:
                if chunk:
                    self.telemetry.byte()
                yield chunk
        finally:
            self.telemetry.finish()

    def close(self):
        self.telemetry.finish()
        self.stream.close()


class Telemetry:
    def __init__(self, clock):
        self.clock = clock
        self.start = self.first = self.last = self.text = self.body = self.end = None
        self.counts = Counter()

    def observe(self, stream):
        response = getattr(stream, "response", None)
        if (
            isinstance(response, httpx.Response)
            and not response.is_stream_consumed
            and isinstance(response.stream, httpx.SyncByteStream)
        ):
            self.body = self.clock()
            response.stream = Body(response.stream, self)

    def byte(self):
        self.last = self.clock()
        if self.first is None:
            self.first = self.last

    def finish(self):
        if self.end is None:
            self.end = self.clock()

    def summary(self):
        self.finish()
        last = self.last if self.last is not None else self.body

        def offset(t):
            return t - self.start if t is not None else None

        return dict(
            first_byte_seconds=offset(self.first),
            last_byte_seconds=offset(self.last),
            first_text_seconds=offset(self.text),
            byte_timing_available=self.body is not None,
            idle_duration_seconds=self.end - last if last is not None else None,
            sse_event_counts=dict(self.counts),
        )


class Transport:
    def __init__(self, provider, model, clock=time.perf_counter):
        self.provider = provider
        self.model = model
        self.clock = clock
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(12)
        self.terminal = None

    def _stop(self, code):
        if code in TERMINAL:
            with self.lock:
                self.terminal = self.terminal or code

    def request(self, instructions, content, *, output_format=None, validate=None):
        start = self.clock()
        telemetry = Telemetry(self.clock)
        record = dict(
            model=self.model,
            status="failed",
            request_sent=False,
            response_id=None,
            error=None,
            usage=None,
            response=None,
        )
        response = None
        parts = []
        with self.slots:
            record["queue_wait_seconds"] = self.clock() - start
            try:
                with self.lock:
                    if self.terminal:
                        raise Invalid(self.terminal)
                    try:
                        client = self.provider.get_client()
                    except Exception as exc:
                        self._stop(type(exc).__name__)
                        raise
                request = dict(
                    model=self.model,
                    instructions=instructions,
                    stream=True,
                    store=False,
                    input=[{"role": "user", "content": content}],
                )
                if output_format is not None:
                    request["text"] = {"format": output_format}
                with self.lock:
                    if self.terminal:
                        raise Invalid(self.terminal)
                    record["request_sent"] = True
                telemetry.start = self.clock()
                stream = client.responses.create(**request)
                telemetry.observe(stream)
                completed = False
                with (
                    stream if hasattr(stream, "__enter__") else nullcontext(stream)
                ) as events:
                    for event in events:
                        kind = event.type
                        telemetry.counts[kind] += 1
                        response = getattr(event, "response", None) or response
                        if kind == "response.output_text.delta":
                            parts.append(event.delta)
                        elif kind == "response.completed":
                            completed = True
                            if not parts:
                                parts.append(getattr(response, "output_text", "") or "")
                        elif kind in {
                            "response.failed",
                            "response.incomplete",
                            "error",
                        }:
                            code = getattr(
                                getattr(response, "error", None), "code", None
                            ) or getattr(event, "code", None)
                            self._stop(code)
                            raise Invalid(code if code in TERMINAL else kind)
                        if telemetry.text is None and parts and parts[-1]:
                            telemetry.text = self.clock()
                require(
                    completed and getattr(response, "status", None) == "completed",
                    "stream incomplete",
                )
                require("".join(parts).strip(), "empty response")
                if validate is not None:
                    validate("".join(parts))
                record["status"] = "completed"
            except Exception as exc:
                code = getattr(exc, "code", None)
                error = code if code in TERMINAL else reason(exc)
                self._stop(error)
                record["error"] = error
            finally:
                record.update(
                    response="".join(parts),
                    response_id=getattr(response, "id", None),
                    usage=counters(getattr(response, "usage", None)),
                    telemetry=telemetry.summary(),
                    request_duration_seconds=self.clock() - start,
                )
        return record


class Reporter(Transport):
    def rewrite(self, payload):
        return self.request(
            INSTRUCTIONS,
            json.dumps(payload, ensure_ascii=False),
            output_format={
                "type": "json_schema",
                "name": "Rewrite",
                "strict": True,
                "schema": Rewrite.model_json_schema(),
            },
            validate=Rewrite.model_validate_json,
        )
