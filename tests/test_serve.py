from __future__ import annotations

import http.client
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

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


class ServeBase(unittest.TestCase):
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


class ServeTests(ServeBase):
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
        self.assertIn("payloadEl.value)", page)
        self.assertNotIn(".trim()", page)
        self.assertNotIn("JSON.parse", page)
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


class HttpHardeningTests(ServeBase):
    def raw_post(self, url: str, path: str, headers: dict[str, str], body: bytes | None = None) -> tuple[int, dict]:
        parts = urlsplit(url)
        merged = {"Host": parts.netloc}
        merged.update(headers)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
        try:
            connection.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
            for name, value in merged.items():
                for one in value if isinstance(value, list) else [value]:
                    connection.putheader(name, one)
            connection.endheaders()
            if body is not None:
                connection.send(body)
            response = connection.getresponse()
            data = response.read()
        finally:
            connection.close()
        try:
            return response.status, json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return response.status, {}

    def test_cross_site_and_malformed_requests_are_refused(self) -> None:
        _trace, url = self.start()
        host = urlsplit(url).netloc
        cases = [
            ({"Host": host, "Content-Type": "application/json"}, b"{}", 411),
            ({"Host": host, "Content-Type": "text/plain", "Content-Length": "2"}, b"{}", 415),
            (
                {
                    "Host": host,
                    "Content-Type": "application/json",
                    "Content-Length": "2",
                    "Origin": "http://evil.example",
                },
                b"{}",
                403,
            ),
            ({"Host": "evil.example", "Content-Type": "application/json", "Content-Length": "2"}, b"{}", 403),
        ]
        for headers, body, expected in cases:
            with self.subTest(expected=expected, headers=sorted(headers)):
                status, _ = self.raw_post(url, "/api/submit", headers, body)
                self.assertEqual(status, expected)
        health = json.loads(self.opener.open(url + "api/health", timeout=10).read().decode("utf-8"))
        self.assertIs(health["submitted"], False)
        same_origin = {
            "Host": host,
            "Content-Type": "application/json",
            "Content-Length": "2",
            "Origin": "http://" + host,
        }
        status, body = self.raw_post(url, "/web/submit", same_origin, b"{}")
        self.assertEqual((status, body["status"]), (200, "success"))

    def test_http_json_uses_the_strict_parser(self) -> None:
        _trace, url = self.start()
        bad = [
            b'{"instructions":"A","instructions":"B"}',
            b'{"instructions":1e999}',
            b'{"instructions":9007199254740993.0}',
            b"[" * 60 + b"]" * 60,
            b'{"instructions":"\\ud800"}',
        ]
        for body in bad:
            with self.subTest(body=body[:40]):
                status, _ = self.post(url + "api/save_instructions", body)
                self.assertEqual(status, 400)
        status, body = self.post(url + "api/save_instructions", b'{"instructions":"A"}')
        self.assertEqual((status, body["status"]), (200, "success"))

    def test_both_routes_parse_identical_raw_bodies_the_same(self) -> None:
        _tools_trace, tools_url = self.start()
        _web_trace, web_url = self.start()
        rejected = b'{"rows":[{"medication":"med-alpha","dose":1,"days":1.0}]}'
        self.assertEqual(
            self.post(tools_url + "api/prescribe", rejected), self.post(web_url + "web/prescribe", rejected)
        )
        accepted = b'{"rows":[{"medication":"med-alpha","dose":1,"days":1}]}'
        self.assertEqual(self.post(tools_url + "api/prescribe", accepted)[1]["status"], "success")
        self.assertEqual(self.post(web_url + "web/prescribe", accepted)[1]["status"], "success")

    def test_malformed_headers_duplicate_types_and_targets_are_refused(self) -> None:
        _trace, url = self.start()
        host = urlsplit(url).netloc
        base = {"Host": host, "Content-Type": "application/json", "Content-Length": "2"}
        cases = [
            (
                {**base, "Bad Header": "value", "Origin": "http://other.invalid", "Transfer-Encoding": "chunked"},
                400,
            ),
            ({**base, "Content-Type": ["application/json", "text/plain"]}, 415),
            ({**base, "Host": "local host"}, 403),
            ({**base, "Host": "localhost#"}, 403),
            ({**base, "Host": "127.0.0.1?"}, 403),
            ({**base, "Content-Length": "9" * 5000}, 413),
        ]
        for headers, expected in cases:
            with self.subTest(headers=sorted(headers)):
                status, _ = self.raw_post(url, "/api/submit", headers, b"{}")
                self.assertEqual(status, expected)
        status, _ = self.raw_post(url, "http://other.invalid:bad/api/submit", base, b"{}")
        self.assertEqual(status, 400)
        health = json.loads(self.opener.open(url + "api/health", timeout=10).read().decode("utf-8"))
        self.assertIs(health["submitted"], False)

    def test_a_wildcard_bind_is_announced_as_loopback(self) -> None:
        from clinic_eval.serve import _public_host

        self.assertEqual(_public_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(_public_host("::"), "127.0.0.1")
        self.assertEqual(_public_host("127.0.0.1"), "127.0.0.1")

    def test_ambiguous_framing_and_host_headers_are_refused(self) -> None:
        _trace, url = self.start()
        host = urlsplit(url).netloc
        base = {"Host": host, "Content-Type": "application/json"}
        cases = [
            ({**base, "Content-Length": "2", "Transfer-Encoding": ""}, b"{}", 400),
            ({**base, "Content-Length": "+2"}, b"{}", 400),
            ({**base, "Content-Length": "0_2"}, b"{}", 400),
            ({**base, "Content-Length": ["2", "3"]}, b"{}", 400),
            ({**base, "Content-Length": "-1"}, b"", 400),
            ({**base, "Host": [host, "evil.example"], "Content-Length": "2"}, b"{}", 403),
            ({**base, "Host": host + "/path", "Content-Length": "2"}, b"{}", 403),
            ({**base, "Host": host + ":bad", "Content-Length": "2"}, b"{}", 403),
            ({**base, "Host": "[", "Content-Length": "2"}, b"{}", 403),
            (
                {**base, "Content-Length": "2", "Origin": ["http://" + host, "http://evil.example"]},
                b"{}",
                403,
            ),
        ]
        for headers, body, expected in cases:
            with self.subTest(headers=sorted(headers)):
                status, _ = self.raw_post(url, "/api/submit", headers, body)
                self.assertEqual(status, expected)
        status, _ = self.raw_post(url, "http://[", {**base, "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 400)
        health = json.loads(self.opener.open(url + "api/health", timeout=10).read().decode("utf-8"))
        self.assertIs(health["submitted"], False)
        status, body = self.raw_post(url, "/api/submit", {**base, "Content-Length": "2"}, b"{}")
        self.assertEqual((status, body["status"]), (200, "success"))


class AdapterResponseTests(unittest.TestCase):
    class _Response:
        def __init__(self, data: bytes) -> None:
            self.data = data

        def read(self) -> bytes:
            return self.data

        def __enter__(self) -> AdapterResponseTests._Response:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    def test_order_tests_passes_names_through_unchanged(self) -> None:
        adapter = HttpAdapter("http://127.0.0.1:1")
        reply = {"status": "failed", "errorCode": "INVALID_INPUT", "output": {}}
        with mock.patch.object(adapter, "_post", return_value=reply) as post:
            adapter.order_tests("AB")
            post.assert_called_once_with("order_test", {"names": "AB"})

    def test_malformed_responses_raise_adapter_error(self) -> None:
        adapter = HttpAdapter("http://127.0.0.1:1")
        bodies = [
            b"{}",
            b'{"status":"success","output":{}}',
            b'{"status":"success","errorCode":null,"output":{"x":NaN}}',
            b"[" * 20000 + b"]" * 20000,
        ]
        for body in bodies:
            with self.subTest(body=body[:30]):
                opener = mock.Mock()
                opener.open.return_value = self._Response(body)
                with mock.patch.object(adapter, "_opener", opener), self.assertRaises(AdapterError):
                    adapter.read_chart()


if __name__ == "__main__":
    unittest.main()
