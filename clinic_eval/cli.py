"""Command line entry point: ``python -m clinic_eval <command>``.

Each command module owns its argument parser; this module only dispatches,
so ``python -m clinic_eval <command> --help`` shows that command's options.
"""

from __future__ import annotations

import argparse

from . import __version__
from .analyze import main as analyze_main
from .leakscan import main as leakscan_main
from .redact import main as redact_main
from .report import main as report_main
from .validate import main as validate_main

COMMANDS = {
    "analyze": analyze_main,
    "leak-scan": leakscan_main,
    "redact": redact_main,
    "report": report_main,
    "validate": validate_main,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clinic-eval",
        description="Rubric-graded evaluation harness for clinical consultation agents.",
    )
    parser.add_argument("--version", action="version", version=f"clinic-eval {__version__}")
    parser.add_argument(
        "command", choices=sorted(COMMANDS), metavar="<command>", help=f"one of: {', '.join(sorted(COMMANDS))}"
    )
    parser.add_argument(
        "args", nargs=argparse.REMAINDER, help="options for the command; run `<command> --help` to see them"
    )
    args = parser.parse_args(argv)
    return int(COMMANDS[args.command](args.args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
