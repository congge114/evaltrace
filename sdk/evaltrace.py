"""Dependency-free tracing. Use 'with' to send inline or 'async with' to offload I/O."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import time
import traceback
import urllib.request
import uuid


def _text(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


class _Scope(dict):
    """A mutable ingest record with lifecycle state kept out of the wire format."""

    def __init__(self, client, record, *, root=False):
        super().__init__(record)
        self.client = client
        self.root = root

    def set_output(self, value):
        if self.root:
            self["output_text"] = _text(value)
        else:
            self["output"] = value

    def __enter__(self):
        now = time.perf_counter()
        if self.root:
            self.origin = now
            self.trace = self
            self.node = {
                "id": str(uuid.uuid4()), "name": self["name"], "kind": "root",
                "status": "ok", "start_ms": 0.0, "input": self.get("input_text"),
            }
        else:
            parent = self.client._current.get()
            if parent is None:
                raise RuntimeError("span() requires an active trace()")
            self.origin = parent.origin
            self.trace = parent.trace
            self.node = self
            self.update(parent_span_id=parent.node["id"], start_ms=(now - self.origin) * 1000)
        self.trace["spans"].append(self.node)
        self.token = self.client._current.set(self)
        return self

    def _finish(self, exc_type, exc, tb):
        end = (time.perf_counter() - self.origin) * 1000
        self.client._current.reset(self.token)
        self.node.update(end_ms=end, duration_ms=end - self.node["start_ms"])
        if exc is not None:
            self.node.update(status="error", error_message=str(exc),
                             error_traceback="".join(traceback.format_exception(exc_type, exc, tb)))
        if self.root:
            if exc is not None:
                self.update(status="error", error_message=str(exc))
            self["e2e_ms"] = end
            self["output_text"] = _text(self.get("output_text"))
            self.node.update(output=self["output_text"], error_message=self.get("error_message"),
                             status="ok" if self["status"] == "ok" else "error")

    def _send(self, failed):
        try:
            self.client.transport(dict(self))
        except Exception:
            # A failed upload must never replace the agent's own exception.
            if not failed:
                raise

    def __exit__(self, exc_type, exc, tb):
        self._finish(exc_type, exc, tb)
        if self.root:
            self._send(exc is not None)

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, tb):
        self._finish(exc_type, exc, tb)
        if self.root:
            await asyncio.to_thread(self._send, exc is not None)


class EvalTraceClient:
    """transport(payload) can replace the synchronous HTTP sender."""

    def __init__(self, base_url="http://127.0.0.1:8000", service_name="agent-app",
                 *, transport=None, timeout=5):
        self.url = base_url.rstrip("/") + "/api/traces/ingest"
        self.service_name = service_name
        self.timeout = timeout
        self.transport = transport or self._post
        self._current = contextvars.ContextVar("evaltrace_scope", default=None)

    def _post(self, payload):
        request = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.load(response)

    def trace(self, name="agent.request", *, input_text=None, trace_id=None, **fields):
        return _Scope(self, {
            "trace_id": trace_id or str(uuid.uuid4()), "service_name": self.service_name,
            "name": name, "input_text": _text(input_text), "status": "ok",
            **fields, "spans": [],
        }, root=True)

    def span(self, name, *, kind="llm", **fields):
        return _Scope(self, {"id": str(uuid.uuid4()), "name": name, "kind": kind,
                             "status": "ok", **fields})

    def traced(self, name=None, *, kind="llm", **fields):
        def decorate(func):
            def scope(args, kwargs):
                data = {"args": list(args), "kwargs": kwargs}
                return self.span(name or func.__name__, kind=kind, input=data, **fields)

            if inspect.iscoroutinefunction(func):
                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    with scope(args, kwargs) as step:
                        result = await func(*args, **kwargs)
                        step.set_output(result)
                        return result
                return async_wrapper

            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                with scope(args, kwargs) as step:
                    result = func(*args, **kwargs)
                    step.set_output(result)
                    return result
            return wrapper
        return decorate


_default = EvalTraceClient()
trace = _default.trace
span = _default.span
