"""Adapter contract: how an agent harness talks to a mock clinic over HTTP.

An adapter wraps one mock clinic server. Every method sends one tool call and
returns the decoded response ``{"status", "errorCode", "output"}``. Failures
of the transport raise ``AdapterError``; a call the clinic rejected (a
``failed`` status) is an ordinary response, not an exception.

Two transports exist, both served by the same session engine:
``mode="tools"`` posts JSON to ``/api/<action>``; ``mode="web"`` posts to the
``/web/<action>`` endpoints the built-in page's fetch calls use.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any

from .common import parse_json

ADAPTER_METHODS = frozenset(
    {
        "read_chart",
        "ask_patient",
        "search_catalog",
        "order_tests",
        "read_results",
        "save_diagnosis",
        "prescribe",
        "treat",
        "save_instructions",
        "submit",
    }
)


class AdapterError(RuntimeError):
    """The mock clinic could not be reached, or answered something that is not a tool response."""


class HttpAdapter:
    """The reference adapter: one HTTP call per tool call."""

    def __init__(self, base_url: str, mode: str = "tools", timeout: float = 30.0) -> None:
        if mode not in ("tools", "web"):
            raise ValueError("mode must be 'tools' or 'web'")
        self._base = base_url.rstrip("/")
        self._prefix = "/api/" if mode == "tools" else "/web/"
        self._timeout = timeout
        # The mock clinic is local: an environment proxy must not intercept it.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = urllib.request.Request(
            self._base + self._prefix + action,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise AdapterError(f"{action}: HTTP {error.code}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            raise AdapterError(f"{action}: {type(error).__name__}") from None
        try:
            result = parse_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise AdapterError(f"{action}: response is not JSON") from None
        if (
            not isinstance(result, dict)
            or not {"status", "errorCode", "output"} <= result.keys()
            or not isinstance(result["status"], str)
            or not (result["errorCode"] is None or isinstance(result["errorCode"], str))
            or not isinstance(result["output"], dict)
        ):
            raise AdapterError(f"{action}: malformed response")
        return result

    def read_chart(self) -> dict[str, Any]:
        return self._post("list_chart", {})

    def ask_patient(self, question: str) -> dict[str, Any]:
        return self._post("ask_patient", {"question": question})

    def search_catalog(self, kind: str, query: str = "") -> dict[str, Any]:
        return self._post("search_catalog", {"kind": kind, "query": query})

    def order_tests(self, names: Any) -> dict[str, Any]:
        # Passed through unchanged: the clinic validates the shape.
        return self._post("order_test", {"names": names})

    def read_results(self) -> dict[str, Any]:
        return self._post("read_results", {})

    def save_diagnosis(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("save_diagnosis", {"items": items})

    def prescribe(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("prescribe", {"rows": rows})

    def treat(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("treat", {"items": items})

    def save_instructions(self, instructions: str) -> dict[str, Any]:
        return self._post("save_instructions", {"instructions": instructions})

    def submit(self) -> dict[str, Any]:
        return self._post("submit", {})


def run_steps(adapter: HttpAdapter, steps: Iterable[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Run ``(method name, keyword arguments)`` steps in order and return their responses.

    This is the reference scripted agent: a fixed list of adapter calls makes
    a run reproducible across the two transports.
    """
    responses: list[dict[str, Any]] = []
    for name, arguments in steps:
        if name not in ADAPTER_METHODS:
            raise AdapterError(f"unknown adapter method {name!r}")
        method = getattr(adapter, name)
        responses.append(method(**arguments))
    return responses
