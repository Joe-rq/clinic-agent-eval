"""HTTP interfaces for the mock clinic: a JSON tool API and a single local web page.

Both routes drive one ``Session``: ``POST /api/<action>`` for agents that
speak JSON, and ``POST /web/<action>`` for the page's fetch calls. Both are
bound to 127.0.0.1 by default; nothing here reaches the network beyond localhost.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import PROG
from .casefile import CaseSpec, load_case
from .clinic import TOOL_ALIASES, Session
from .common import MAX_DEPTH, emit_json, ensure_distinct_output, parse_json
from .privacy import has_lone_surrogate

MAX_BODY_BYTES = 1_048_576
# A payload sits two levels below the event, and the envelope adds its own:
# keep enough headroom that every written event stays within the trace depth limit.
MAX_PAYLOAD_DEPTH = MAX_DEPTH - 8
WEB_ACTIONS = (
    "list_chart",
    "ask_patient",
    "search_catalog",
    "order_test",
    "read_results",
    "save_diagnosis",
    "prescribe",
    "treat",
    "save_instructions",
    "submit",
)


def _has_surrogate(value: Any) -> bool:
    """True when any key or string in the JSON value holds an unpaired surrogate."""
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if has_lone_surrogate(item):
                return True
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and has_lone_surrogate(key):
                    return True
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _page(case: CaseSpec) -> str:
    """The single-page clinic UI. It only calls ``/web/<action>`` on its own origin."""
    title = html.escape(case.title or case.case_id)
    case_id = html.escape(case.case_id)
    options = "\n".join(f'<option value="{html.escape(name)}">{html.escape(name)}</option>' for name in WEB_ACTIONS)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mock Clinic · {title}</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1rem; color: #1f2328; }}
code, pre, textarea {{ font-family: ui-monospace, monospace; }}
textarea {{ width: 100%; min-height: 5rem; }}
button {{ padding: .35rem .9rem; cursor: pointer; }}
pre {{ background: #f6f8fa; padding: .75rem; border-radius: 6px; overflow: auto; max-height: 26rem; }}
.row {{ display: flex; gap: .75rem; align-items: center; flex-wrap: wrap; }}
.hint {{ color: #57606a; font-size: .9rem; }}
</style>
</head>
<body>
<h1>Mock Clinic · {title}</h1>
<p>病例 <code>{case_id}</code></p>
<p class="hint">本页只调用本机服务：每个操作都会写进服务端 trace；提交时由服务端写入 chart_snapshot。</p>
<div class="row">
  <label>操作 <select id="action">{options}</select></label>
  <button id="call" type="button">调用 /web/&lt;action&gt;</button>
  <button id="refresh" type="button">查看病历</button>
</div>
<textarea id="payload" spellcheck="false">{{}}</textarea>
<h2>最近一次响应</h2>
<pre id="response">（尚未调用）</pre>
<h2>当前病历</h2>
<pre id="chart">（点「查看病历」读取）</pre>
<script>
const ENDPOINT = "/web/";
const actionEl = document.getElementById("action");
const payloadEl = document.getElementById("payload");
const responseEl = document.getElementById("response");
const chartEl = document.getElementById("chart");
async function post(action, bodyText) {{
  const reply = await fetch(ENDPOINT + encodeURIComponent(action), {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: bodyText
  }});
  const raw = await reply.text();
  responseEl.textContent = "HTTP " + reply.status + " · " + action + "\n" + raw;
  return raw;
}}
document.getElementById("call").addEventListener("click", async () => {{
  await post(actionEl.value, payloadEl.value);
}});
document.getElementById("refresh").addEventListener("click", async () => {{
  chartEl.textContent = await post("list_chart", "{{}}");
}});
</script>
</body>
</html>
"""


class ClinicServer(ThreadingHTTPServer):
    """The HTTP server: one session shared by the tool API and the web page."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], session: Session, case: CaseSpec) -> None:
        self.session = session
        self.case = case
        self.page = _page(case).encode("utf-8")
        host = address[0]
        # Even on a wildcard bind the Host header must name a loopback host.
        self.allowed_hosts: set[str] = {host, "localhost", "127.0.0.1", "::1"} - {"0.0.0.0", "::", ""}
        super().__init__(address, ClinicHandler)


class ClinicHandler(BaseHTTPRequestHandler):
    server: ClinicServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def _headers_ok(self) -> bool:
        return not getattr(self.headers, "defects", None)

    def _host_ok(self) -> bool:
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            return False
        host_header = values[0]
        if not host_header or re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host_header) is None:
            return False
        try:
            parsed = urlsplit("//" + host_header)
            port = parsed.port
        except ValueError:
            return False
        if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password is not None:
            return False
        if parsed.hostname is None or parsed.hostname not in self.server.allowed_hosts:
            return False
        return port is None or 0 <= port <= 65535

    def _origin_ok(self) -> bool:
        origins = self.headers.get_all("Origin")
        if origins is None:
            return True
        hosts = self.headers.get_all("Host") or []
        return len(origins) == 1 and len(hosts) == 1 and origins[0] == "http://" + hosts[0]

    def _target_path(self) -> str | None:
        target = self.path
        # Origin-form only ("/path"): no absolute targets, no control characters.
        if not target.startswith("/") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
            return None
        try:
            return urlsplit(target).path
        except ValueError:
            return None

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        if not self._headers_ok():
            self._json(400, {"error": "malformed headers"})
            return
        if not self._host_ok():
            self._json(403, {"error": "forbidden host"})
            return
        path = self._target_path()
        if path is None:
            self._json(400, {"error": "invalid request target"})
            return
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", self.server.page)
        elif path == "/api/health":
            self._json(
                200,
                {"ok": True, "caseId": self.server.case.case_id, "submitted": self.server.session.submitted},
            )
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        if not self._headers_ok():
            self._json(400, {"error": "malformed headers"})
            return
        if not self._host_ok():
            self._json(403, {"error": "forbidden host"})
            return
        if not self._origin_ok():
            self._json(403, {"error": "cross-origin request refused"})
            return
        path = self._target_path()
        if path is None:
            self._json(400, {"error": "invalid request target"})
            return
        action = None
        for prefix in ("/api/", "/web/"):
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                action = path[len(prefix) :]
                break
        if action is None or action not in TOOL_ALIASES:
            self._json(404, {"error": "unknown action"})
            return
        content_types = self.headers.get_all("Content-Type")
        if (
            content_types is None
            or len(content_types) != 1
            or content_types[0].split(";")[0].strip().lower() != "application/json"
        ):
            self._json(415, {"error": "Content-Type must be application/json"})
            return
        if self.headers.get_all("Transfer-Encoding") is not None:
            self._json(400, {"error": "Transfer-Encoding is not supported"})
            return
        raw_lengths = self.headers.get_all("Content-Length")
        if raw_lengths is None:
            self._json(411, {"error": "Content-Length required"})
            return
        if len(raw_lengths) != 1 or not raw_lengths[0].isascii() or not raw_lengths[0].isdigit():
            self._json(400, {"error": "invalid Content-Length"})
            return
        digits = raw_lengths[0].lstrip("0") or "0"
        limit = str(MAX_BODY_BYTES)
        if len(digits) > len(limit) or (len(digits) == len(limit) and digits > limit):
            self._json(413, {"error": "request body too large"})
            return
        length = int(digits)
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._json(400, {"error": "incomplete request body"})
            return
        try:
            text = raw.decode("utf-8")
            payload = parse_json(text, max_depth=MAX_PAYLOAD_DEPTH)
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._json(400, {"error": "invalid json"})
            return
        if _has_surrogate(payload):
            self._json(400, {"error": "invalid unicode"})
            return
        result = self.server.session.invoke(action, payload)
        self._json(200, result)


def create_server(
    case: CaseSpec,
    trace_path: Path | str,
    run_id: str = "run-demo",
    budget_seconds: float | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    clock: Callable[[], Any] | None = None,
) -> tuple[ClinicServer, Session]:
    """Bind the port first, then claim the trace file and record ``run_started``."""
    session = Session(
        case,
        run_id=run_id,
        trace_path=trace_path,
        budget_seconds=budget_seconds,
        clock=clock,
        start=False,
    )
    server = ClinicServer((host, port), session, case)
    try:
        session.start()
    except BaseException:
        server.server_close()
        raise
    return server, session


def _public_host(bound_host: str) -> str:
    """The address a local client can actually use; a wildcard bind is shown as loopback."""
    return "127.0.0.1" if bound_host in ("0.0.0.0", "::", "") else bound_host


def serve_in_thread(server: ClinicServer) -> threading.Thread:
    """Start serving in a daemon thread and return it."""
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} serve", description="Serve one synthetic case as a mock clinic")
    parser.add_argument("--case", type=Path, required=True, help="CaseSpec JSON file")
    parser.add_argument(
        "--trace", type=Path, required=True, help="where to write the server-side trace (must not exist)"
    )
    parser.add_argument("--run-id", default="run-demo")
    parser.add_argument("--budget-seconds", default=None, help="overrides the case's time budget")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default="0")
    args = parser.parse_args(argv)
    # Converted here, not by argparse: its error message would echo the raw value.
    try:
        port = int(args.port)
    except ValueError:
        raise ValueError("invalid --port value") from None
    if not 0 <= port <= 65535:
        raise ValueError("--port out of range")
    budget: float | None = None
    if args.budget_seconds is not None:
        try:
            budget = float(args.budget_seconds)
        except ValueError:
            raise ValueError("invalid --budget-seconds value") from None
    case = load_case(args.case)
    ensure_distinct_output(args.trace, args.case)
    server, _session = create_server(
        case, args.trace, run_id=args.run_id, budget_seconds=budget, host=args.host, port=port
    )
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    trace = _session.trace_path or str(args.trace)
    emit_json(
        {
            "url": f"http://{_public_host(bound_host)}:{bound_port}/",
            "bind": f"{bound_host}:{bound_port}",
            "trace": trace,
            "caseId": case.case_id,
        }
    )
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
