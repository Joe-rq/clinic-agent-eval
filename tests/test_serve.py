from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from clinic_eval.adapter import AdapterError, HttpAdapter, run_steps
from clinic_eval.common import load_jsonl
from clinic_eval.serve import create_server, serve_in_thread
from clinic_eval.validate import validate
from helpers import make_case

CLOCK_START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class SteppingClock:
    """Every clock read moves forward by a fixed step, so both runs see the same timeline."""

    def __init__(self, step_seconds: float = 1.0) -> None:
        self.moment = CLOCK_START
        self.step = timedelta(seconds=step_seconds)

    def __call__(self) -> datetime:
        moment = self.moment
        self.moment += self.step
        return moment


def demo_case() -> object:
    return make_case(results={"test-alpha": {"text": "未见异常", "delayMs": 1000}})


STEPS = [
    ("read_chart", {}),
    ("ask_patient", {"question": "咳嗽多久了？"}),
    ("search_catalog", {"kind": "tests", "query": "cbc"}),
    ("order_tests", {"names": ["test-alpha"]}),
    ("read_results", {}),
    ("save_diagnosis", {"items": [{"name": "dx-alpha", "certainty": "confirmed"}]}),
    ("prescribe", {"rows": [{"medication": "med-alpha", "dose": 2, "frequency": "每日2次", "days": 3}]}),
    ("treat", {"items": [{"name": "proc-alpha", "frequency": "每日1次", "total": 3}]}),
    ("save_instructions", {"instructions": "多饮水"}),
    ("submit", {}),
]


class ServeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start(self) -> tuple[Path, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        trace = Path(tmp.name) / "trace.jsonl"
        server, _session = create_server(demo_case(), trace, run_id="run-serve", clock=SteppingClock())
        serve_in_thread(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        return trace, f"http://{host}:{port}/"

    def post(self, url: str, body: bytes) -> tuple[int, dict]:
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_tool_api_round_trip_writes_a_valid_trace(self) -> None:
        trace, url = self.start()
        responses = run_steps(HttpAdapter(url, mode="tools"), STEPS)
        self.assertEqual(responses[0]["output"]["chiefComplaint"], "咳嗽两天")
        self.assertEqual(responses[4]["output"]["status"], "ready")
        self.assertEqual(responses[-1]["output"], {"timeBudgetExhausted": False, "remainingSeconds": 590.0})
        events = load_jsonl(trace)
        self.assertEqual(validate(events)[0], [])
        self.assertEqual(events[-3]["tool"], "chart_snapshot")
        self.assertEqual(events[-3]["output"]["diagnosis"], [{"name": "dx-alpha", "certainty": "confirmed"}])

    def test_web_interface_produces_the_same_snapshot(self) -> None:
        tools_trace, tools_url = self.start()
        web_trace, web_url = self.start()
        run_steps(HttpAdapter(tools_url, mode="tools"), STEPS)
        run_steps(HttpAdapter(web_url, mode="web"), STEPS)
        tools_events = load_jsonl(tools_trace)
        web_events = load_jsonl(web_trace)
        self.assertEqual(validate(tools_events)[0], [])
        self.assertEqual(validate(web_events)[0], [])
        keys = ("tool", "input", "output", "status", "errorCode", "caseId", "runId")
        self.assertEqual(
            [{key: event[key] for key in keys} for event in tools_events],
            [{key: event[key] for key in keys} for event in web_events],
        )
        snapshots = [event["output"] for event in tools_events if event["tool"] == "chart_snapshot"]
        web_snapshots = [event["output"] for event in web_events if event["tool"] == "chart_snapshot"]
        self.assertEqual(snapshots, web_snapshots)

    def test_the_page_is_served_and_points_at_the_web_endpoints(self) -> None:
        _trace, url = self.start()
        with self.opener.open(url, timeout=10) as response:
            page = response.read().decode("utf-8")
            self.assertEqual(response.headers.get_content_type(), "text/html")
        self.assertIn("Mock Clinic", page)
        self.assertIn("/web/", page)
        for action in ("list_chart", "ask_patient", "submit"):
            self.assertIn(action, page)
        with self.opener.open(url + "api/health", timeout=10) as response:
            health = json.loads(response.read().decode("utf-8"))
        self.assertEqual(health, {"ok": True, "caseId": "case-demo", "submitted": False})

    def test_bad_requests_get_clear_http_errors(self) -> None:
        _trace, url = self.start()
        status, body = self.post(url + "api/mystery", b"{}")
        self.assertEqual(status, 404)
        self.assertIn("error", body)
        status, body = self.post(url + "api/ask_patient", b"{not json")
        self.assertEqual(status, 400)
        status, body = self.post(url + "web/ask_patient", b"[1, 2]")
        self.assertEqual(status, 200)
        self.assertEqual((body["status"], body["errorCode"]), ("failed", "INVALID_PAYLOAD"))
        for text in (b'{"question": NaN}', b'{"question": 1e999}'):
            status, body = self.post(url + "api/ask_patient", text)
            self.assertEqual(status, 400)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.opener.open(url + "nothing-here", timeout=10)
        self.assertEqual(caught.exception.code, 404)

    def test_adapter_rejects_bad_arguments(self) -> None:
        with self.assertRaises(ValueError):
            HttpAdapter("http://127.0.0.1:1", mode="mystery")
        adapter = HttpAdapter("http://127.0.0.1:1")
        with self.assertRaises(AdapterError):
            run_steps(adapter, [("_post", {})])


if __name__ == "__main__":
    unittest.main()
