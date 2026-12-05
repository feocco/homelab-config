#!/usr/bin/env python3
"""Prove the xAI client cannot reach a write, and that readings parse."""
from __future__ import annotations

import ast
import datetime as dt
import http.client
import importlib.util
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path


HERE = Path(__file__).resolve().parent
EXPORTER_PATH = HERE / "exporters" / "api_credit_exporter.py"
KEY = "test-management-key"
TOKEN = "test-functions-token"
TEAM = "team/test"
NOW = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.timezone.utc)
ENV_KEYS = (
    "XAI_MANAGEMENT_KEY",
    "XAI_TEAM_ID",
    "HOMELAB_FUNCTIONS_URL",
    "HOMELAB_FUNCTIONS_TOKEN",
    "API_CREDIT_REQUEST_TIMEOUT_SECONDS",
)

WRITE_PATHS = (
    "/v1/billing/teams/{team_id}/prepaid/balance",
    "/v1/billing/teams/{team_id}/prepaid/top-up",
    "/v1/billing/teams/{team_id}/payment-methods",
    "/v1/billing/teams/{team_id}/billing-info",
    "/v1/billing/teams/{team_id}/invoices",
    "/v1/billing/teams/{team_id}/postpaid/invoice/preview",
    "/v1/billing/teams/{team_id}/postpaid/spending-limits",
    "/v1/billing/teams/{team_id}/usage",
    "/v1/anything",
)
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
FORBIDDEN_SOURCE = (
    "top-up",
    "topup",
    "payment",
    "invoice",
    "billing-info",
    "desiredSoftSpendingLimit",
    "desired_soft_spending_limit",
)


def load_exporter():
    spec = importlib.util.spec_from_file_location("api_credit_exporter", EXPORTER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EXPORTER = load_exporter()


def http_error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", http.client.HTTPMessage(), io.BytesIO(body))


class Response:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def seven_days(amount: str) -> list[dict[str, object]]:
    points = []
    for day in range(23, 30):
        points.append({"timestamp": f"2026-11-{day:02d}T00:00:00Z", "values": [amount]})
    return points


class ExporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.exporter = EXPORTER
        state = self.exporter.STATE
        with state.lock:
            state.last_attempt = 0.0
            state.last_success = 0.0
            state.success = False
            state.error_reason = "not_collected"
            state.balance_usd = Decimal("0")
            state.burn_usd = Decimal("0")
        self.saved_env = {name: os.environ.get(name) for name in ENV_KEYS}
        self.saved_urlopen = urllib.request.urlopen
        self.calls: list[urllib.request.Request] = []
        for name in ENV_KEYS:
            os.environ.pop(name, None)
        urllib.request.urlopen = self.rejected_urlopen
        self.stdout = io.StringIO()

    def tearDown(self) -> None:
        urllib.request.urlopen = self.saved_urlopen
        for name, value in self.saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def rejected_urlopen(self, req: urllib.request.Request, timeout: float | None = None):
        self.calls.append(req)
        raise AssertionError(f"socket opened for {req.method} {req.full_url}")

    def configured(self) -> None:
        os.environ["XAI_MANAGEMENT_KEY"] = KEY
        os.environ["XAI_TEAM_ID"] = TEAM
        os.environ["HOMELAB_FUNCTIONS_URL"] = "http://functions.invalid"
        os.environ["HOMELAB_FUNCTIONS_TOKEN"] = TOKEN

    def assert_no_secrets(self, text: str) -> None:
        self.assertNotIn(KEY, text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(TEAM, text)

    def test_allowlist_is_the_three_reads(self) -> None:
        self.assertEqual(
            self.exporter.ALLOWED_CALLS,
            frozenset({
                ("GET", "/v1/billing/teams/{team_id}/prepaid/balance"),
                ("GET", "/v1/billing/teams/{team_id}/postpaid/spending-limits"),
                ("POST", "/v1/billing/teams/{team_id}/usage"),
            }),
        )

    def test_no_write_or_other_call_opens_a_socket(self) -> None:
        seen = []
        for method in METHODS:
            for path in WRITE_PATHS:
                if (method, path) in self.exporter.ALLOWED_CALLS:
                    continue
                with self.assertRaises(self.exporter.XaiCallRejected) as caught:
                    self.exporter.xai_request(method, path, TEAM, {"amount": {"val": "1"}}, KEY, 1)
                self.assertEqual(str(caught.exception), "xai_call_rejected")
                self.assertNotIn(KEY, str(caught.exception))
                self.assertNotIn(TEAM, str(caught.exception))
                seen.append((method, path))
        self.assertIn(("POST", self.exporter.SPENDING_LIMITS_PATH), seen)
        self.assertIn(("POST", "/v1/billing/teams/{team_id}/prepaid/top-up"), seen)
        self.assertIn(("POST", "/v1/billing/teams/{team_id}/payment-methods"), seen)
        self.assertIn(("PUT", self.exporter.SPENDING_LIMITS_PATH), seen)
        self.assertIn(("DELETE", self.exporter.BALANCE_PATH), seen)
        self.assertEqual(self.calls, [])

    def test_placeholder_credentials_do_not_open_a_socket(self) -> None:
        cases = (("replace_me", "team-test"), (KEY, "replace_me"), ("", TEAM), (KEY, "  "))
        for key, team in cases:
            with self.assertRaises(RuntimeError) as caught:
                self.exporter.xai_request("GET", self.exporter.BALANCE_PATH, team, None, key, 1)
            self.assertEqual(str(caught.exception), "not configured")
            self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_source_has_two_urlopen_sites_and_no_write_endpoints(self) -> None:
        source = EXPORTER_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        sites: list[str] = []

        class Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.stack: list[str] = []

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.stack.append(node.name)
                self.generic_visit(node)
                self.stack.pop()

            def visit_Call(self, node: ast.Call) -> None:
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "urlopen":
                    sites.append(self.stack[-1] if self.stack else "")
                self.generic_visit(node)

        Visitor().visit(tree)
        self.assertEqual(sites, ["xai_request", "report_credit"])
        self.assertEqual(source.count("management-api.x.ai"), 1)
        for text in FORBIDDEN_SOURCE:
            self.assertNotIn(text, source)

    def test_not_configured_exports_zero_and_does_not_call_out(self) -> None:
        cases = (
            ("", TEAM),
            ("replace_me", TEAM),
            ("  replace_me  ", TEAM),
            (KEY, ""),
            (KEY, "replace_me"),
            (KEY, " replace_me "),
        )
        for key, team in cases:
            self.calls.clear()
            os.environ["XAI_MANAGEMENT_KEY"] = key
            os.environ["XAI_TEAM_ID"] = team
            with redirect_stdout(self.stdout):
                self.exporter.collect(NOW)
            text = self.exporter.render_metrics().decode()
            self.assertIn('api_credit_balance_usd{provider="xai"} 0\n', text)
            self.assertIn('api_credit_burn_usd_per_day{provider="xai"} 0\n', text)
            self.assertIn('api_credit_exporter_up{provider="xai",reason="not configured"} 0\n', text)
            self.assertEqual(self.calls, [])
        self.assert_no_secrets(self.stdout.getvalue())

    def test_missing_env_is_not_configured(self) -> None:
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        text = self.exporter.render_metrics().decode()
        self.assertIn('reason="not configured"', text)
        self.assertEqual(self.calls, [])

    def test_reading_posts_the_six_fields_and_only_the_three_xai_calls(self) -> None:
        self.configured()
        urllib.request.urlopen = self.success_urlopen
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        methods_and_paths = [(call.method, urllib.parse.urlparse(call.full_url).path) for call in self.calls]
        self.assertEqual(
            methods_and_paths,
            [
                ("GET", "/v1/billing/teams/team%2Ftest/prepaid/balance"),
                ("GET", "/v1/billing/teams/team%2Ftest/postpaid/spending-limits"),
                ("POST", "/v1/billing/teams/team%2Ftest/usage"),
                ("POST", "/v1/credits/report"),
            ],
        )
        for call in self.calls[:3]:
            self.assertEqual(call.get_header("Authorization"), f"Bearer {KEY}")
            self.assertNotIn("top-up", call.full_url)
            self.assertNotIn(TEAM, call.full_url)
        usage = json.loads(self.calls[2].data.decode())
        self.assertEqual(usage["analyticsRequest"]["values"], [{"name": "usd", "aggregation": "AGGREGATION_SUM"}])
        self.assertEqual(usage["analyticsRequest"]["timeUnit"], "TIME_UNIT_DAY")
        self.assertEqual(usage["analyticsRequest"]["timeRange"]["startTime"], "2026-11-23 00:00:00")
        self.assertEqual(usage["analyticsRequest"]["timeRange"]["endTime"], "2026-11-30 00:00:00")
        self.assertEqual(usage["analyticsRequest"]["timeRange"]["timezone"], "Etc/GMT")
        self.assertEqual(usage["analyticsRequest"]["groupBy"], [])
        report = json.loads(self.calls[3].data.decode())
        self.assertEqual(
            set(report),
            {"provider", "service", "kind", "balance_usd", "daily_burn_usd", "observed_at"},
        )
        self.assertEqual(report["provider"], "xai")
        self.assertEqual(report["service"], "homelab-monitor")
        self.assertEqual(report["kind"], "balance")
        self.assertEqual(report["balance_usd"], 12.34)
        self.assertEqual(report["daily_burn_usd"], 1.5)
        self.assertEqual(report["observed_at"], "2026-11-30T12:00:00+00:00")
        self.assertEqual(self.calls[3].get_header("Authorization"), f"Bearer {TOKEN}")
        text = self.exporter.render_metrics().decode()
        self.assertIn('api_credit_balance_usd{provider="xai"} 12.34\n', text)
        self.assertIn('api_credit_burn_usd_per_day{provider="xai"} 1.5\n', text)
        self.assertIn('api_credit_exporter_up{provider="xai",reason="ok"} 1\n', text)
        self.assert_no_secrets(self.stdout.getvalue())
        self.assert_no_secrets(text)

    def test_http_error_body_is_not_logged_and_later_calls_do_not_run(self) -> None:
        self.configured()

        def fail_balance(req: urllib.request.Request, timeout: float | None = None):
            self.calls.append(req)
            raise http_error(req.full_url, 403, KEY.encode())

        urllib.request.urlopen = fail_balance
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0].full_url.endswith("/prepaid/balance"))
        self.assertNotIn(KEY, self.stdout.getvalue())
        text = self.exporter.render_metrics().decode()
        self.assertIn('reason="xai_http_403"', text)
        self.assertIn('api_credit_exporter_up{provider="xai",reason="xai_http_403"} 0\n', text)

    def test_report_failure_keeps_the_reading_and_marks_down(self) -> None:
        self.configured()

        def fail_report(req: urllib.request.Request, timeout: float | None = None):
            self.calls.append(req)
            if req.full_url.endswith("/v1/credits/report"):
                raise http_error(req.full_url, 400, b'{"error":"unknown field"}')
            return self.success_body(req)

        urllib.request.urlopen = fail_report
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        self.assertEqual(len(self.calls), 4)
        text = self.exporter.render_metrics().decode()
        self.assertIn('api_credit_balance_usd{provider="xai"} 12.34\n', text)
        self.assertIn('reason="report_http_400"', text)
        self.assertNotIn(KEY, self.stdout.getvalue())

    def test_clearing_the_key_zeros_a_previous_reading(self) -> None:
        self.configured()
        urllib.request.urlopen = self.success_urlopen
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        os.environ["XAI_MANAGEMENT_KEY"] = "replace_me"
        self.calls.clear()
        with redirect_stdout(self.stdout):
            self.exporter.collect(NOW)
        self.assertEqual(self.calls, [])
        text = self.exporter.render_metrics().decode()
        self.assertIn('api_credit_balance_usd{provider="xai"} 0\n', text)
        self.assertIn('reason="not configured"', text)

    def test_balance_cents_and_burn_windows(self) -> None:
        # Official example: a $10 PURCHASE is amount.val "-1000" and total.val "-1000".
        self.assertEqual(self.exporter.balance_from_payload({"total": {"val": "-1000"}}), Decimal("10"))
        self.assertEqual(self.exporter.balance_from_payload({"total": {"val": "-4114"}}), Decimal("41.14"))
        self.assertEqual(self.exporter.balance_from_payload({"total": {"val": "0"}}), Decimal("0"))
        self.assertEqual(self.exporter.balance_from_payload({"total": {"val": 0}}), Decimal("0"))
        for bad in ({}, {"total": {}}, {"total": {"val": "abc"}}, {"total": {"val": 12.5}}, {"total": " -1000"}):
            with self.assertRaises(RuntimeError):
                self.exporter.balance_from_payload(bad)
        payload = {"timeSeries": [{"dataPoints": seven_days("1.5")}], "limitReached": False}
        self.assertEqual(self.exporter.burn_from_usage(payload), Decimal("1.5"))
        split = {
            "timeSeries": [
                {"dataPoints": seven_days("1")},
                {"dataPoints": seven_days("0.5")},
            ],
            "limitReached": False,
        }
        self.assertEqual(self.exporter.burn_from_usage(split), Decimal("1.5"))
        self.assertEqual(self.exporter.burn_from_usage({"timeSeries": [], "limitReached": False}), Decimal("0"))
        with self.assertRaises(RuntimeError):
            self.exporter.burn_from_usage({"timeSeries": [{"dataPoints": seven_days("1")[:6]}]})
        with self.assertRaises(RuntimeError):
            self.exporter.burn_from_usage({"timeSeries": [{"dataPoints": seven_days("1")}], "limitReached": True})

    def success_body(self, req: urllib.request.Request) -> Response:
        path = urllib.parse.urlparse(req.full_url).path
        if path.endswith("/prepaid/balance") and req.method == "GET":
            return Response(b'{"total":{"val":"-1234"}}')
        if path.endswith("/postpaid/spending-limits") and req.method == "GET":
            return Response(b'{"spendingLimits":{"effectiveSl":{"val":"0"}}}')
        if path.endswith("/usage") and req.method == "POST":
            body = {"timeSeries": [{"dataPoints": seven_days("1.5")}], "limitReached": False}
            return Response(json.dumps(body).encode())
        if path == "/v1/credits/report" and req.method == "POST":
            return Response(b"{}")
        raise AssertionError(f"unexpected {req.method} {path}")

    def success_urlopen(self, req: urllib.request.Request, timeout: float | None = None) -> Response:
        self.calls.append(req)
        return self.success_body(req)


class BlindAlertRuleTest(unittest.TestCase):
    """The low and out pushes live in homelab-functions; this rule only says the exporter feeding it went blind."""

    def rule(self) -> str:
        text = (HERE / "grafana" / "provisioning" / "alerting" / "rules.yml").read_text(encoding="utf-8")
        start = text.index("- uid: homelab_api_credit_watch_blind")
        return text[start:]

    def test_rule_watches_exporter_up_for_an_hour(self) -> None:
        rule = self.rule()
        self.assertIn("expr: api_credit_exporter_up == bool 0", rule)
        self.assertIn("for: 1h", rule)
        self.assertIn("service: xai", rule)

    def test_balance_threshold_is_not_duplicated_in_grafana(self) -> None:
        text = (HERE / "grafana" / "provisioning" / "alerting" / "rules.yml").read_text(encoding="utf-8")
        self.assertNotIn("api_credit_balance_usd", text)
        self.assertNotIn("api_credit_burn_usd_per_day", text)


if __name__ == "__main__":
    unittest.main()
