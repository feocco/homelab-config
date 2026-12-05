#!/usr/bin/env python3
"""Read-only xAI credit sidecar.

The management client can open a socket for three calls only. Any other
method or path raises before urllib runs.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


API_BASE = "https://management-api.x.ai"
PROVIDER = "xai"
SERVICE = "homelab-monitor"
REPORT_PATH = "/v1/credits/report"

BALANCE_PATH = "/v1/billing/teams/{team_id}/prepaid/balance"
SPENDING_LIMITS_PATH = "/v1/billing/teams/{team_id}/postpaid/spending-limits"
USAGE_PATH = "/v1/billing/teams/{team_id}/usage"

ALLOWED_CALLS = frozenset({
    ("GET", BALANCE_PATH),
    ("GET", SPENDING_LIMITS_PATH),
    ("POST", USAGE_PATH),
})

NOT_CONFIGURED = "not configured"


class XaiCallRejected(RuntimeError):
    def __init__(self, method: str, path_template: str) -> None:
        super().__init__("xai_call_rejected")
        self.method = method
        self.path_template = path_template


@dataclass
class ExporterState:
    lock: threading.RLock = field(default_factory=threading.RLock)
    last_attempt: float = 0.0
    last_success: float = 0.0
    success: bool = False
    error_reason: str = "not_collected"
    balance_usd: Decimal = Decimal("0")
    burn_usd: Decimal = Decimal("0")


STATE = ExporterState()


def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def configured(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    if not value or value == "replace_me":
        return None
    return value


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def format_observed(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def json_number(value: Decimal) -> float:
    quantized = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    number = float(quantized)
    if not math.isfinite(number):
        raise RuntimeError("amount_not_finite")
    return number


def metric_number(value: Decimal) -> str:
    quantized = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def usage_body(now: dt.datetime) -> dict[str, Any]:
    today = now.astimezone(dt.timezone.utc).date()
    start = today - dt.timedelta(days=7)
    return {
        "analyticsRequest": {
            "timeRange": {
                "startTime": f"{start.isoformat()} 00:00:00",
                "endTime": f"{today.isoformat()} 00:00:00",
                "timezone": "Etc/GMT",
            },
            "timeUnit": "TIME_UNIT_DAY",
            "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
            "groupBy": [],
            "filters": [],
        }
    }


def xai_request(
    method: str,
    path_template: str,
    team_id: str,
    payload: dict[str, Any] | None,
    api_key: str,
    timeout: int,
) -> dict[str, Any]:
    if (method, path_template) not in ALLOWED_CALLS:
        raise XaiCallRejected(method, path_template)
    api_key = api_key.strip()
    team_id = team_id.strip()
    if not api_key or api_key == "replace_me" or not team_id or team_id == "replace_me":
        raise RuntimeError(NOT_CONFIGURED)
    quoted = urllib.parse.quote(team_id, safe="")
    url = f"{API_BASE}{path_template.format(team_id=quoted)}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {api_key}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        finally:
            exc.close()
        raise RuntimeError(f"xai_http_{exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("xai_unreachable") from None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("xai_bad_json") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("xai_not_object")
    return parsed


def balance_from_payload(payload: dict[str, Any]) -> Decimal:
    total = payload.get("total")
    if not isinstance(total, dict) or "val" not in total:
        raise RuntimeError("balance_missing_total")
    raw = total["val"]
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise RuntimeError("balance_not_cents")
    try:
        cents = Decimal(str(raw))
    except InvalidOperation as exc:
        raise RuntimeError("balance_not_cents") from exc
    # Prepaid totals use billing sign: purchases are negative USD cents,
    # so available credit in dollars is -total.val / 100.
    # https://docs.x.ai/developers/rest-api-reference/management/billing
    return -cents / Decimal(100)


def burn_from_usage(payload: dict[str, Any]) -> Decimal:
    if payload.get("limitReached") is True:
        raise RuntimeError("usage_limit_reached")
    series = payload.get("timeSeries")
    if not isinstance(series, list):
        raise RuntimeError("usage_missing_series")
    if not series:
        return Decimal("0")
    by_day: dict[str, Decimal] = {}
    for item in series:
        if not isinstance(item, dict):
            raise RuntimeError("usage_bad_series")
        points = item.get("dataPoints")
        if not isinstance(points, list):
            raise RuntimeError("usage_missing_points")
        for point in points:
            if not isinstance(point, dict):
                raise RuntimeError("usage_bad_point")
            stamp = point.get("timestamp")
            values = point.get("values")
            if not isinstance(stamp, str) or not stamp:
                raise RuntimeError("usage_missing_timestamp")
            if not isinstance(values, list) or not values:
                raise RuntimeError("usage_missing_value")
            try:
                amount = Decimal(str(values[0]))
            except InvalidOperation as exc:
                raise RuntimeError("usage_bad_value") from exc
            by_day[stamp] = by_day.get(stamp, Decimal("0")) + amount
    if len(by_day) != 7:
        raise RuntimeError("usage_expected_7_days")
    total = sum(by_day.values(), Decimal("0"))
    if total < 0:
        raise RuntimeError("usage_negative")
    return total / Decimal(7)


def report_body(balance: Decimal, burn: Decimal, observed: dt.datetime) -> dict[str, Any]:
    return {
        "provider": PROVIDER,
        "service": SERVICE,
        "kind": "balance",
        "balance_usd": json_number(balance),
        "daily_burn_usd": json_number(burn),
        "observed_at": format_observed(observed),
    }


def report_credit(balance: Decimal, burn: Decimal, observed: dt.datetime, timeout: int) -> None:
    base = os.getenv("HOMELAB_FUNCTIONS_URL", "").strip().rstrip("/")
    token = os.getenv("HOMELAB_FUNCTIONS_TOKEN", "").strip()
    if not base or base == "replace_me" or not token or token == "replace_me":
        raise RuntimeError("report_not_configured")
    payload = json.dumps(report_body(balance, burn, observed)).encode("utf-8")
    req = urllib.request.Request(
        f"{base}{REPORT_PATH}",
        data=payload,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        finally:
            exc.close()
        raise RuntimeError(f"report_http_{exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("report_unreachable") from None


def read_credits(team_id: str, api_key: str, timeout: int, now: dt.datetime) -> tuple[Decimal, Decimal]:
    balance_payload = xai_request("GET", BALANCE_PATH, team_id, None, api_key, timeout)
    xai_request("GET", SPENDING_LIMITS_PATH, team_id, None, api_key, timeout)
    usage_payload = xai_request("POST", USAGE_PATH, team_id, usage_body(now), api_key, timeout)
    return balance_from_payload(balance_payload), burn_from_usage(usage_payload)


def reason_text(exc: BaseException) -> str:
    text = str(exc).splitlines()[0][:180] if str(exc) else ""
    return text or exc.__class__.__name__


def remember(balance: Decimal, burn: Decimal, *, ok: bool, reason: str) -> None:
    with STATE.lock:
        STATE.balance_usd = balance
        STATE.burn_usd = burn
        STATE.success = ok
        STATE.error_reason = reason
        if ok:
            STATE.last_success = time.time()


def store_failure(reason: str, *, zero: bool) -> None:
    with STATE.lock:
        STATE.success = False
        STATE.error_reason = reason
        if zero:
            STATE.balance_usd = Decimal("0")
            STATE.burn_usd = Decimal("0")


def collect(now: dt.datetime | None = None) -> None:
    moment = now or utc_now()
    timeout = env_int("API_CREDIT_REQUEST_TIMEOUT_SECONDS", 20)
    with STATE.lock:
        STATE.last_attempt = time.time()
    api_key = configured("XAI_MANAGEMENT_KEY")
    team_id = configured("XAI_TEAM_ID")
    if api_key is None or team_id is None:
        store_failure(NOT_CONFIGURED, zero=True)
        print("api credit collection skipped: not configured", flush=True)
        return
    try:
        balance, burn = read_credits(team_id, api_key, timeout, moment)
    except RuntimeError as exc:
        reason = reason_text(exc)
        store_failure(reason, zero=False)
        print(f"api credit collection failed: {reason}", flush=True)
        return
    except Exception as exc:  # noqa: BLE001 - the scrape must keep serving metrics.
        store_failure(exc.__class__.__name__, zero=False)
        print(f"api credit collection failed: {exc.__class__.__name__}", flush=True)
        return
    try:
        report_credit(balance, burn, moment, timeout)
    except RuntimeError as exc:
        reason = reason_text(exc)
        remember(balance, burn, ok=False, reason=reason)
        print(f"api credit collection failed: {reason}", flush=True)
        return
    except Exception as exc:  # noqa: BLE001 - the scrape must keep serving metrics.
        remember(balance, burn, ok=False, reason=exc.__class__.__name__)
        print(f"api credit collection failed: {exc.__class__.__name__}", flush=True)
        return
    remember(balance, burn, ok=True, reason="ok")


def prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def metric_line(name: str, value: str, labels: dict[str, str]) -> str:
    label_text = ",".join(f'{key}="{prom_escape(val)}"' for key, val in labels.items())
    return f"{name}{{{label_text}}} {value}"


def render_metrics() -> bytes:
    with STATE.lock:
        success = STATE.success
        reason = STATE.error_reason or "none"
        balance = STATE.balance_usd
        burn = STATE.burn_usd
    provider = {"provider": PROVIDER}
    lines = [
        "# HELP api_credit_balance_usd Prepaid credit balance in USD.",
        "# TYPE api_credit_balance_usd gauge",
        metric_line("api_credit_balance_usd", metric_number(balance), provider),
        "# HELP api_credit_burn_usd_per_day Mean daily USD spend over the previous 7 complete UTC days.",
        "# TYPE api_credit_burn_usd_per_day gauge",
        metric_line("api_credit_burn_usd_per_day", metric_number(burn), provider),
        "# HELP api_credit_exporter_up Whether the last credit collection and report succeeded.",
        "# TYPE api_credit_exporter_up gauge",
        metric_line("api_credit_exporter_up", "1" if success else "0", {**provider, "reason": reason}),
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib API name.
        if self.path == "/healthz":
            body = b'{"ok":true}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/metrics":
            payload = render_metrics()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:
        if args and len(args) >= 2 and str(args[1]).startswith(("4", "5")):
            print(f"{self.address_string()} - {fmt % args}", flush=True)


def interval_seconds() -> int:
    value = env_int("API_CREDIT_CACHE_TTL_SECONDS", 900)
    return value if value > 0 else 900


def collect_loop() -> None:
    while True:
        started = time.monotonic()
        try:
            collect()
        except Exception as exc:  # noqa: BLE001 - the loop has to outlive one failure.
            print(f"api credit collection failed: {exc.__class__.__name__}", flush=True)
        remaining = interval_seconds() - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)


def main() -> None:
    port = env_int("API_CREDIT_EXPORTER_PORT", 9109)
    threading.Thread(target=collect_loop, name="api-credit-collect", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"api-credit-exporter listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
