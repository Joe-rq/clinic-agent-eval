#!/usr/bin/env python3
"""Replay a case's reference steps through the mock clinic and write a fresh trace.

Usage::

    uv run python cases/run_reference.py case-fever-cough --output /tmp/trace.jsonl
    uv run python cases/run_reference.py cases/case-fever-cough --output /tmp/trace.jsonl --mode web

The run uses a fixed stepping clock, so the event envelopes (apart from the
real wall-clock ``durationMs``) match the committed ``reference.jsonl``.
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clinic_eval.adapter import ADAPTER_METHODS, HttpAdapter, run_steps  # noqa: E402
from clinic_eval.casefile import load_case  # noqa: E402
from clinic_eval.privacy import safe_mask  # noqa: E402
from clinic_eval.serve import create_server, serve_in_thread  # noqa: E402

CLOCK_START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class SteppingClock:
    """Every clock read moves forward one second, making the trace deterministic."""

    def __init__(self, step_seconds: float = 1.0) -> None:
        self.moment = CLOCK_START
        self.step = timedelta(seconds=step_seconds)

    def __call__(self) -> datetime:
        moment = self.moment
        self.moment += self.step
        return moment


def load_steps(case_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    """Load ``reference_steps.json`` as ``(method, arguments)`` pairs for ``run_steps``."""
    document = json.loads((case_dir / "reference_steps.json").read_text(encoding="utf-8"))
    if not isinstance(document, list) or not document:
        raise ValueError("reference_steps.json must be a non-empty list")
    steps: list[tuple[str, dict[str, Any]]] = []
    for index, entry in enumerate(document):
        if not isinstance(entry, dict) or set(entry) != {"method", "arguments"}:
            raise ValueError(f"reference_steps.json[{index}] must have method and arguments")
        method, arguments = entry["method"], entry["arguments"]
        if not isinstance(method, str) or method not in ADAPTER_METHODS:
            raise ValueError(f"reference_steps.json[{index}].method is not an adapter method")
        if not isinstance(arguments, dict):
            raise ValueError(f"reference_steps.json[{index}].arguments must be an object")
        try:
            inspect.signature(getattr(HttpAdapter, method)).bind(None, **arguments)
        except TypeError:
            raise ValueError(f"reference_steps.json[{index}].arguments do not match {method}") from None
        steps.append((method, arguments))
    return steps


def run_reference(
    case_dir: Path | str,
    output: Path | str,
    *,
    mode: str = "tools",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Serve ``case_dir`` on a loopback port, replay its steps, and return a small summary."""
    directory = Path(case_dir)
    target = Path(output)
    if target.exists():
        raise ValueError("output trace already exists; choose a new path")
    case = load_case(directory / "case.json")
    steps = load_steps(directory)
    server, session = create_server(
        case,
        target,
        run_id=run_id or f"reference-{case.case_id}",
        clock=SteppingClock(),
        host="127.0.0.1",
        port=0,
    )
    thread = serve_in_thread(server)
    try:
        host, port = server.server_address
        adapter = HttpAdapter(f"http://{host}:{port}/", mode=mode)
        try:
            responses = run_steps(adapter, steps)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise RuntimeError(
                f"{type(error).__name__} during reference steps; trace may be left at {target}"
            ) from None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    for index, response in enumerate(responses):
        if response["status"] not in ("success", "partial"):
            raise ValueError(
                f"reference step {index} was rejected ({response['errorCode']}); "
                f"trace was left at {target}; choose a new path or remove it before retrying"
            )
    return {
        "output": safe_mask(str(target)),
        "caseId": case.case_id,
        "mode": mode,
        "runId": session.run_id,
        "steps": len(steps),
        "events": len(session.events),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cases/run_reference.py", description=__doc__.splitlines()[0])
    parser.add_argument("case", help="case id under cases/ or a case directory")
    parser.add_argument("--output", required=True, type=Path, help="trace path to write (must not exist)")
    parser.add_argument("--mode", choices=("tools", "web"), default="tools", help="HTTP endpoint family to use")
    parser.add_argument("--run-id", default=None, help="runId to write into the trace")
    args = parser.parse_args(argv)
    candidate = Path(args.case)
    case_dir = candidate if candidate.is_dir() else ROOT / "cases" / args.case
    try:
        summary = run_reference(case_dir, args.output, mode=args.mode, run_id=args.run_id)
    except (OSError, ValueError, RuntimeError, TypeError) as error:
        message = safe_mask(f"{type(error).__name__}: {error}")
        sys.stderr.write(json.dumps({"error": message[:500]}, ensure_ascii=False) + "\n")
        return 2
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
