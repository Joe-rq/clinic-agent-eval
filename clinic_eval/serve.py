"""HTTP interfaces for the mock clinic: a JSON tool API and a single local web page.

Both routes drive one ``Session``: ``POST /api/<action>`` for agents that
speak JSON, and ``POST /web/<action>`` for the page's fetch calls. Both bound
to 127.0.0.1 by default; nothing here reaches the network beyond localhost.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import PROG
from .casefile import CaseSpec, load_case
from .clinic import TOOL_ALIASES, Session
from .common import emit_json

MAX_BODY_BYTES = 1_048_576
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


def _reject_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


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
async function call(action, payload) {{
  const reply = await fetch(ENDPOINT + encodeURIComponent(action), {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: JSON.stringify(payload)
  }});
  const body = await reply.json();
  responseEl.textContent = JSON.stringify({{ action, http: reply.status, body }}, null, 2);
  return body;
}}
document.getElementById("call").addEventListener("click", async () => {{
  let payload;
  try {{
    payload = JSON.parse(payloadEl.value || "{{}}");
  }} catch (error) {{
    responseEl.textContent = "JSON 解析失败：" + error.message;
    return;
  }}
  await call(actionEl.value, payload);
}});
document.getElementById("refresh").addEventListener("click", async () => {{
  const body = await call("list_chart", {{}});
  chartEl.textContent = JSON.stringify(body.output ?? body, null, 2);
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

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        path = urlsplit(self.path).path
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
        path = urlsplit(self.path).path
        action = None
        for prefix in ("/api/", "/web/"):
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                action = path[len(prefix) :]
                break
        if action is None or action not in TOOL_ALIASES:
            self._json(404, {"error": "unknown action"})
            return
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            self._json(400, {"error": "invalid Content-Length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._json(413, {"error": "request body too large"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float)
        except (UnicodeDecodeError, ValueError):
            self._json(400, {"error": "invalid json"})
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
    """Build the session and its HTTP server without starting the serve loop."""
    session = Session(case, run_id=run_id, trace_path=trace_path, budget_seconds=budget_seconds, clock=clock)
    server = ClinicServer((host, port), session, case)
    return server, session


def serve_in_thread(
    server: ClinicServer,
) -> threading.Thread:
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
    parser.add_argument("--budget-seconds", type=float, default=None, help="overrides the case's time budget")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    case = load_case(args.case)
    server, _session = create_server(
        case, args.trace, run_id=args.run_id, budget_seconds=args.budget_seconds, host=args.host, port=args.port
    )
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    emit_json({"url": f"http://{bound_host}:{bound_port}/", "trace": str(args.trace), "caseId": case.case_id})
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
