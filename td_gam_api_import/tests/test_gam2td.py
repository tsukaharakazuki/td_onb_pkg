"""Offline tests for gam2td. No network, no Google Ad Manager and no Treasure Data access.

Run from the td_gam_api_import/ directory:  pytest -q
The GAM responses below follow the documented REST v1 shapes; the live API has not been called.
"""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pyscript import gam2td as g  # noqa: E402

NETWORK = "123456789"
TOKEN_URL_FRAGMENT = "oauth2.googleapis.com/token"


class ScriptError(BaseException):
    """BaseException so that the client's `except Exception` retry logic cannot swallow it."""


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.content = b"x" if payload is not None else b""

    def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class FakeSession:
    """Scripted HTTP. Each entry: (expected_method, url_fragment, response)."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.auth = None

    def _take(self, method, url, **details):
        self.requests.append({"method": method, "url": url, **details})
        if not self.script:
            raise ScriptError(f"unexpected request {method} {url}")
        want_method, fragment, response = self.script.pop(0)
        if want_method != method or fragment not in url:
            raise ScriptError(f"expected {want_method} ...{fragment}, got {method} {url}")
        return response

    def post(self, url, data=None, timeout=None):
        return self._take("POST", url, data=data)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None,
                allow_redirects=None):
        return self._take(method, url, params=dict(params or {}), json=json, headers=headers)


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class FakeStore:
    def __init__(self):
        self.loads, self.swaps = [], []

    def load(self, table, frame, if_exists, batch):
        self.loads.append((table, if_exists, batch, len(frame)))
        return len(frame)

    def swap(self, table, staging):
        self.swaps.append((table, staging))

    def close(self):
        pass


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, **_kwargs):
        for base, response in self.routes.items():
            if url.startswith(base + "/"):
                return response
        raise ConnectionError(url)


def token(access="AT1", expires_in=3600):
    return FakeResponse(200, {"access_token": access, "expires_in": expires_in})


def ok(payload):
    return FakeResponse(200, payload)


def make_client(script, clock=None):
    clock = clock or FakeClock()
    session = FakeSession(script)
    client = g.GamClient(NETWORK, "my-proj-1",
                         {"client_id": "cid", "client_secret": "csecret", "refresh_token": "rtoken"},
                         session=session, sleep=clock.sleep, clock=clock.now)
    return client, session, clock


def gam_base(**overrides):
    cfg = {"network_code": NETWORK, "gcp_project_id": "my-proj-1", "report_timezone": "",
           "daily": {"relative_range": "LAST_365_DAYS"}, "include_archived_line_items": True}
    cfg.update(overrides)
    return cfg


def daily_row(day="2026-12-01", order_id="7", order_name="Order A", li_id="6378470710",
              li_name="SP1st", imps="81683", clicks="167", viewable="0", measurable="60000"):
    return {
        "dimensionValues": [{"stringValue": day}, {"intValue": order_id}, {"stringValue": order_name},
                            {"intValue": li_id}, {"stringValue": li_name}],
        "metricValueGroups": [{"primaryValues": [{"intValue": imps}, {"intValue": clicks},
                                                 {"intValue": viewable}, {"intValue": measurable}]}],
    }


SAMPLE_LINE_ITEM = {
    "name": f"networks/{NETWORK}/lineItems/7498205448",
    "displayName": "SP1st rectangle",
    "order": f"networks/{NETWORK}/orders/3001",
    "orderDisplayName": "Campaign A",
    "status": "DELIVERING",
    "lineItemType": "SPONSORSHIP",
    "costType": "CPM",
    "rate": {"currencyCode": "JPY", "units": "0", "nanos": 500000000},
    "goal": {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "125000"},
    "startTime": "2026-12-01T00:00:00Z",
    "endTime": "2026-12-31T23:59:59Z",
    "priority": 6,
    "archived": True,
    "notes": "125,000 imp",
}


# ---------------------------------------------------------------- OAuth / HTTP
def test_refresh_token_is_fetched_once_and_reused():
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}", ok({"timeZone": "Asia/Tokyo"})),
        ("GET", f"networks/{NETWORK}", ok({})),
    ])
    client.request("GET", f"networks/{NETWORK}")
    client.request("GET", f"networks/{NETWORK}")
    assert len([r for r in session.requests if r["method"] == "POST"]) == 1
    headers = session.requests[1]["headers"]
    assert headers["Authorization"] == "Bearer AT1"
    assert headers["x-goog-user-project"] == "my-proj-1"


def test_token_is_refreshed_after_expiry():
    clock = FakeClock()
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token("AT1", expires_in=100)),
        ("GET", f"networks/{NETWORK}", ok({})),
        ("POST", TOKEN_URL_FRAGMENT, token("AT2")),
        ("GET", f"networks/{NETWORK}", ok({})),
    ], clock)
    client.request("GET", f"networks/{NETWORK}")
    clock.t += 200
    client.request("GET", f"networks/{NETWORK}")
    assert session.requests[3]["headers"]["Authorization"] == "Bearer AT2"


def test_401_refreshes_once_then_fails():
    client, _, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token("AT1")),
        ("GET", f"networks/{NETWORK}", FakeResponse(401, {"error": {"message": "expired"}})),
        ("POST", TOKEN_URL_FRAGMENT, token("AT2")),
        ("GET", f"networks/{NETWORK}", FakeResponse(401, {"error": {"message": "denied"}})),
    ])
    with pytest.raises(g.GamApiError) as info:
        client.request("GET", f"networks/{NETWORK}")
    assert info.value.status == 401


def test_429_is_retried_then_succeeds():
    client, _, clock = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}", FakeResponse(429, headers={"Retry-After": "3"})),
        ("GET", f"networks/{NETWORK}", ok({"timeZone": "Asia/Tokyo"})),
    ])
    assert client.request("GET", f"networks/{NETWORK}") == {"timeZone": "Asia/Tokyo"}
    assert clock.slept == [3.0]


def test_error_message_never_contains_the_refresh_token(monkeypatch):
    monkeypatch.setenv("GAM_REFRESH_TOKEN", "rtoken-secret-value")
    client, _, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}", FakeResponse(403, {"error": {
            "message": "caller rtoken-secret-value lacks access"}})),
    ])
    with pytest.raises(g.GamApiError) as info:
        client.request("GET", f"networks/{NETWORK}")
    assert "rtoken-secret-value" not in str(info.value)
    assert "HTTP 403" in str(info.value)


def test_list_all_follows_next_page_token():
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}/lineItems", ok({"lineItems": [{"a": 1}], "nextPageToken": "P2"})),
        ("GET", f"networks/{NETWORK}/lineItems", ok({"lineItems": [{"a": 2}]})),
    ])
    items = g.list_all(client, f"networks/{NETWORK}/lineItems", "lineItems")
    assert items == [{"a": 1}, {"a": 2}]
    assert session.requests[2]["params"]["pageToken"] == "P2"


# --------------------------------------------------------------------- reports
def test_find_or_create_reuses_existing_report():
    name = g.daily_display_name("LAST_365_DAYS")
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}/reports", ok({"reports": [
            {"displayName": "someone else", "name": f"networks/{NETWORK}/reports/1"},
            {"displayName": name, "name": f"networks/{NETWORK}/reports/55"},
        ]})),
    ])
    assert g.find_or_create_report(client, name, "LAST_365_DAYS", g.DAILY_DIMENSIONS,
                                   g.DAILY_METRICS) == f"networks/{NETWORK}/reports/55"
    assert not [r for r in session.requests if r["method"] == "POST" and "reports" in r["url"]
                and "token" not in r["url"]]


def test_find_or_create_creates_report_when_missing():
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}/reports", ok({"reports": []})),
        ("POST", f"networks/{NETWORK}/reports", ok({"name": f"networks/{NETWORK}/reports/77"})),
    ])
    name = g.find_or_create_report(client, g.daily_display_name("LAST_365_DAYS"), "LAST_365_DAYS",
                                   g.DAILY_DIMENSIONS, g.DAILY_METRICS)
    assert name == f"networks/{NETWORK}/reports/77"
    body = session.requests[2]["json"]["report"]
    definition = body["reportDefinition"]
    assert definition["dateRange"] == {"relative": "LAST_365_DAYS"}
    assert definition["reportType"] == "HISTORICAL"
    assert definition["dimensions"] == list(g.DAILY_DIMENSIONS)
    assert definition["metrics"] == list(g.DAILY_METRICS)


def test_run_report_polls_operation_until_done():
    op = f"networks/{NETWORK}/operations/reports/runs/9"
    client, session, clock = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("POST", f"networks/{NETWORK}/reports/77:run", ok({"name": op})),
        ("GET", op, ok({"name": op, "done": False})),
        ("GET", op, ok({"name": op, "done": True, "response": {
            "reportResult": f"networks/{NETWORK}/reports/77/results/88"}})),
    ])
    result = g.run_report(client, f"networks/{NETWORK}/reports/77")
    assert result == f"networks/{NETWORK}/reports/77/results/88"
    assert session.requests[2]["url"].endswith(f"/{op}")
    assert clock.slept == [5]


def test_run_report_error_is_raised():
    op = f"networks/{NETWORK}/operations/reports/runs/9"
    client, _, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("POST", f"networks/{NETWORK}/reports/77:run", ok({"name": op})),
        ("GET", op, ok({"name": op, "done": True, "error": {"message": "report too large"}})),
    ])
    with pytest.raises(RuntimeError, match="report too large"):
        g.run_report(client, f"networks/{NETWORK}/reports/77")


def test_iter_report_rows_paginates_fetch_rows():
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", "results/88:fetchRows", ok({"rows": [{"n": 1}], "nextPageToken": "T"})),
        ("GET", "results/88:fetchRows", ok({"rows": [{"n": 2}]})),
    ])
    rows = list(g.iter_report_rows(client, f"networks/{NETWORK}/reports/77/results/88"))
    assert rows == [{"n": 1}, {"n": 2}]
    assert session.requests[2]["params"]["pageToken"] == "T"


# ------------------------------------------------------------------ value parsing
def test_read_value_handles_oneof_and_int64_strings():
    assert g.read_value({"intValue": "6378470710"}) == 6378470710
    assert g.read_value({"doubleValue": 4.25}) == 4.25
    assert g.read_value({"stringValue": "Line Item #1"}) == "Line Item #1"
    assert g.read_value({}) is None


@pytest.mark.parametrize("value, expected", [
    ("2026-12-01", (2026, 12, 1)),
    ({"year": 2026, "month": 12, "day": 1}, (2026, 12, 1)),
    (20261201, (2026, 12, 1)),
])
def test_parse_report_date_accepts_known_representations(value, expected):
    day = g.parse_report_date(value)
    assert (day.year, day.month, day.day) == expected


def test_parse_report_date_rejects_unknown_format():
    with pytest.raises(RuntimeError, match="Unrecognized DATE"):
        g.parse_report_date("Dec 1")


def test_resource_id_and_money_amount():
    assert g.resource_id(f"networks/{NETWORK}/lineItems/42") == 42
    assert g.resource_id(None) is None
    assert g.money_amount({"currencyCode": "JPY", "units": "12", "nanos": 500000000}) == 12.5
    assert g.money_amount(None) is None


# --------------------------------------------------------------------- resources
def test_line_item_row_maps_typed_fields():
    row = g.line_item_row(SAMPLE_LINE_ITEM)
    assert row["line_item_id"] == 7498205448
    assert row["order_id"] == 3001
    assert row["rate_currency_code"] == "JPY"
    assert row["rate_amount"] == 0.5
    assert row["goal_units"] == "125000"
    assert row["archived"] is True
    assert json.loads(row["raw_json"])["displayName"] == "SP1st rectangle"


def test_order_row_maps_delivered_totals():
    row = g.order_row({"name": f"networks/{NETWORK}/orders/3001", "displayName": "Campaign A",
                       "status": "DELIVERING", "currencyCode": "JPY",
                       "impressionsDelivered": "490272", "totalClicksDelivered": "1500",
                       "totalViewableImpressionsDelivered": "0", "archived": False})
    assert row["order_id"] == 3001
    assert row["impressions_delivered"] == "490272"
    assert row["archived"] is False


def test_daily_record_computes_ctr_viewable_rate_and_report_day_time():
    epoch, record = g.daily_record(daily_row(viewable="30000", measurable="60000"), "Asia/Tokyo")
    assert record["report_date"] == "2026-12-01"
    assert record["impressions"] == 81683
    assert record["clicks"] == 167
    assert record["ctr"] == pytest.approx(167 / 81683)
    assert record["viewable_rate"] == pytest.approx(0.5)
    assert epoch == int(datetime(2026, 12, 1, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp())


def test_daily_record_handles_zero_impressions_without_division():
    _, record = g.daily_record(daily_row(imps="0", clicks="0", viewable="0", measurable="0"), "Asia/Tokyo")
    assert record["ctr"] is None
    assert record["viewable_rate"] is None


def test_daily_record_rejects_row_with_wrong_shape():
    row = daily_row()
    row["dimensionValues"] = row["dimensionValues"][:3]
    with pytest.raises(RuntimeError, match="does not match the report definition"):
        g.daily_record(row, "Asia/Tokyo")


# ----------------------------------------------------------------- configuration
def test_resolve_timezone_uses_network_zone_by_default():
    assert g.resolve_timezone("", {"timeZone": "Asia/Tokyo"}) == "Asia/Tokyo"


def test_resolve_timezone_rejects_mismatch_with_network():
    with pytest.raises(RuntimeError, match="differs from the network time zone"):
        g.resolve_timezone("America/New_York", {"timeZone": "Asia/Tokyo"})


def test_resolve_timezone_rejects_unknown_zone_name():
    with pytest.raises(RuntimeError, match="Unknown time zone"):
        g.resolve_timezone("", {"timeZone": "Mars/Olympus"})


def test_validate_gam_accepts_valid_config_and_rejects_placeholders():
    cfg = g.validate_gam(gam_base())
    assert cfg["network_code"] == NETWORK
    assert cfg["relative_range"] == "LAST_365_DAYS"
    with pytest.raises(RuntimeError, match="network_code"):
        g.validate_gam(gam_base(network_code="your_network_code"))
    with pytest.raises(RuntimeError, match="gcp_project_id"):
        g.validate_gam(gam_base(gcp_project_id="your-gcp-project-id-"))
    with pytest.raises(RuntimeError, match="gcp_project_id"):
        g.validate_gam(gam_base(gcp_project_id="your-gcp-project-id"))
    with pytest.raises(RuntimeError, match="relative_range"):
        g.validate_gam(gam_base(daily={"relative_range": "LAST_FOREVER"}))


def test_settings_rejects_placeholder_database(monkeypatch):
    monkeypatch.setenv("TD_DATABASE", "your_database_name")
    monkeypatch.setenv("TD_API_KEY", "x")
    with pytest.raises(RuntimeError, match="td.database"):
        g.settings()


def test_resolve_td_endpoint_finds_region_with_the_tables():
    routes = {
        "https://api.treasuredata.com": FakeResponse(401),
        "https://api.treasuredata.co.jp": FakeResponse(200, {"tables": [{"name": "gam_orders"}]}),
    }
    assert g.resolve_td_endpoint("key", "db_one", "auto", expect_tables=["gam_orders"],
                                 http=FakeHttp(routes)) == "https://api.treasuredata.co.jp"


def test_preflight_rejects_bad_gam_config_before_any_network_call(monkeypatch):
    monkeypatch.setenv("TD_DATABASE", "db_one")
    monkeypatch.setenv("TD_API_KEY", "x")
    monkeypatch.setenv("WRITE_ENABLED", "false")
    with pytest.raises(RuntimeError, match="network_code"):
        g.preflight(gam=gam_base(network_code="your_network_code"),
                    targets={"line_items": True, "orders": True, "line_item_daily": True})


# ------------------------------------------------------------------ typed writes
def test_build_frame_uses_typed_columns_and_meta():
    frame = g.build_frame(
        [{"line_item_id": 1, "rate_amount": 0.5, "line_item_name": "A"},
         {"line_item_id": None, "rate_amount": None, "line_item_name": None}],
        g.SCHEMAS["line_items"], [100, 100], "run1", 1, "2026-12-18T00:00:00+00:00")
    assert frame["time"].dtype == "int64"
    assert str(frame["line_item_id"].dtype) == "Int64"
    assert frame["line_item_id"].tolist()[0] == 1
    assert frame["rate_amount"].tolist() == [0.5, None]
    assert frame["import_batch"].tolist() == ["1", "1"]
    assert frame["import_run_id"].tolist() == ["run1", "run1"]


def test_snapshot_sink_flushes_in_batches_then_swaps():
    store = FakeStore()
    sink = g.SnapshotSink(store, "gam_orders", g.SCHEMAS["orders"], "run1", flush_records=2)
    for n in range(5):
        sink.add(g.order_row({"name": f"networks/{NETWORK}/orders/{n}"}), 100)
    assert sink.commit() == 5
    assert store.loads == [("gam_orders_tmp", "overwrite", 1, 2),
                           ("gam_orders_tmp", "append", 2, 2),
                           ("gam_orders_tmp", "append", 3, 1)]
    assert store.swaps == [("gam_orders", "gam_orders_tmp")]


def test_snapshot_sink_with_no_rows_keeps_the_existing_table():
    store = FakeStore()
    sink = g.SnapshotSink(store, "gam_orders", g.SCHEMAS["orders"], "run1", flush_records=2)
    assert sink.commit() == 0
    assert store.loads == [] and store.swaps == []


# ---------------------------------------------------------------- end to end (fake GAM)
def test_daily_import_writes_full_snapshot_from_paged_report():
    op = f"networks/{NETWORK}/operations/reports/runs/9"
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}/reports", ok({"reports": [
            {"displayName": g.daily_display_name("LAST_365_DAYS"), "name": f"networks/{NETWORK}/reports/55"}]})),
        ("POST", f"networks/{NETWORK}/reports/55:run", ok({"name": op})),
        ("GET", op, ok({"name": op, "done": True, "response": {
            "reportResult": f"networks/{NETWORK}/reports/55/results/88"}})),
        ("GET", "results/88:fetchRows", ok({"rows": [daily_row(), daily_row(day="2026-12-02")],
                                             "nextPageToken": "NEXT"})),
        ("GET", "results/88:fetchRows", ok({"rows": [daily_row(day="2026-12-03")]})),
    ])
    store = FakeStore()
    sink = g.SnapshotSink(store, "gam_line_item_daily", g.SCHEMAS["line_item_daily"], "run1", flush_records=10)
    fetched = g.import_line_item_daily(client, g.validate_gam(gam_base()), sink, "Asia/Tokyo")
    assert fetched == 3
    assert sink.commit() == 3
    assert store.loads == [("gam_line_item_daily_tmp", "overwrite", 1, 3)]
    assert store.swaps == [("gam_line_item_daily", "gam_line_item_daily_tmp")]


def test_line_items_import_applies_archived_filter():
    client, session, _ = make_client([
        ("POST", TOKEN_URL_FRAGMENT, token()),
        ("GET", f"networks/{NETWORK}/lineItems", ok({"lineItems": [SAMPLE_LINE_ITEM]})),
    ])
    store = FakeStore()
    sink = g.SnapshotSink(store, "gam_line_items", g.SCHEMAS["line_items"], "run1", flush_records=10)
    count = g.import_line_items(client, g.validate_gam(gam_base(include_archived_line_items=False)),
                                sink, 100)
    assert count == 1
    assert session.requests[1]["params"]["filter"] == "archived = false"
