"""Command line entry point: ``python -m clinic_eval <command>``.

Each command module owns its argument parser; this module only dispatches,
so ``python -m clinic_eval <command> --help`` shows that command's options.

Exit codes: 0 when the command succeeded, 1 when the command ran and found
something to report (a validation error, a denied term), 2 when the tool
itself could not run (unreadable input, bad argument).
"""

from __future__ import annotations

import argparse
import sys

from . import PROG, __version__
from .analyze import main as analyze_main
from .common import emit_json
from .compare import main as compare_main
from .leakscan import main as leakscan_main
from .lint_rubric import main as lint_rubric_main
from .privacy import mask_text
from .redact import main as redact_main
from .report import main as report_main
from .score import main as score_main
from .serve import main as serve_main
from .validate import main as validate_main

COMMANDS = {
    "analyze": analyze_main,
    "compare": compare_main,
    "leak-scan": leakscan_main,
    "lint-rubric": lint_rubric_main,
    "redact": redact_main,
    "report": report_main,
    "score": score_main,
    "serve": serve_main,
    "validate": validate_main,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=PROG, description="Rubric-graded evaluation harness for clinical consultation agents."
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument(
        "command", choices=sorted(COMMANDS), metavar="<command>", help=f"one of: {', '.join(sorted(COMMANDS))}"
    )
    parser.add_argument(
        "args", nargs=argparse.REMAINDER, help="options for the command; run `<command> --help` to see them"
    )
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](args.args)
    except (OSError, ValueError, RuntimeError, RecursionError, OverflowError) as error:
        # The error text can name paths, values or keys: mask it like any output.
        message = mask_text(f"{type(error).__name__}: {error}")
        emit_json({"error": message[:500]}, stream=sys.stderr)
        return 2
