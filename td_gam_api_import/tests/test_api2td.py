"""Offline tests for api2td. No network and no Treasure Data access.

Run from the td_gam_api_import/ directory:  pytest -q
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pyscript import api2td as m  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.auth = None

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class ScriptedClient:
    """Stands in for ApiClient in pagination tests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, path, params=None):
        self.requests.append((path, dict(params or {})))
        return self.responses.pop(0)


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
    """Routes keyed by TD base URL; matches any request under that base."""

    def __init__(self, routes):
        self.routes = routes

    def get(self, url, **_kwargs):
        for base, response in self.routes.items():
            if url.startswith(base + "/"):
                return response
        raise ConnectionError(url)


def base_api(**overrides):
    cfg = {"base_url": "https://api.example.com/v1", "auth": {"type": "none"}}
    cfg.update(overrides)
    return cfg


def target(**overrides):
    cfg = {"enabled": True, "path": "/items", "records_path": "data", "params": {},
           "table": "api_items", "write_mode": "replace", "pagination": {"type": "none"}}
    cfg.update(overrides)
    return cfg


def records(*ids):
    return [{"id": i} for i in ids]


def no_sleep(_seconds):
    return None


def make_client(responses, api_cfg=None, secret=""):
    session = FakeSession(responses)
    return m.ApiClient(api_cfg or base_api(), secret, session=session, sleep=no_sleep), session


# ------------------------------------------------------------------- naming / rows
def test_column_names_are_ascii_and_reserved_names_are_renamed():
    assert m.column_name("Customer Name") == "customer_name"
    assert m.column_name("time") == "src_time"
    assert m.column_name("raw_json") == "src_raw_json"
    assert m.column_name("target_name") == "src_target_name"
    assert m.column_name("2024sales") == "c_2024sales"
    assert m.column_name("会員ID").startswith("id_")
    assert m.column_name("会員名") != m.column_name("会員ID")


def test_build_row_flattens_nested_objects_and_keeps_raw_json():
    record = {"id": 1, "Customer": {"name": "A", "address": {"zip": "100"}},
              "tags": ["x", "y"], "active": True, "time": 999}
    row = m.build_row(record)
    assert row["id"] == "1"
    assert row["customer_name"] == "A"
    assert row["customer_address_zip"] == "100"
    assert row["tags"] == '["x", "y"]'
    assert row["active"] == "true"
    assert row["src_time"] == "999"
    assert json.loads(row["raw_json"])["time"] == 999


def test_column_map_and_name_collisions():
    assert m.build_row({"a b": 1}, {"a b": "first"})["first"] == "1"
    row = m.build_row({"a b": 1, "a_b": 2})
    assert row["a_b"] == "1"
    assert row["a_b_2"] == "2"


def test_frame_columns_are_text_and_time_is_int():
    frame = m.build_frame([{"a": "1"}, {"b": None, "a": "x"}], run_id="run1", batch=1,
                          imported_at=1700000000, target_name="users")
    assert frame["time"].dtype == "int64"
    assert frame["a"].tolist() == ["1", "x"]
    assert frame["import_batch"].tolist() == ["1", "1"]
    assert frame["target_name"].tolist() == ["users", "users"]
    assert frame["b"].tolist() == [None, None]


# --------------------------------------------------------------------- pagination
def test_page_mode_sends_page_and_size_and_stops_on_short_page():
    client = ScriptedClient([FakeResponse(payload={"data": records(1, 2)}),
                             FakeResponse(payload={"data": records(3)})])
    cfg = target(pagination={"type": "page", "page_param": "page",
                             "size_param": "per_page", "size": 2})
    ids = [r["id"] for page in m.iter_pages(client, cfg) for r in page]
    assert ids == [1, 2, 3]
    assert client.requests[0][1] == {"page": 1, "per_page": 2}
    assert client.requests[1][1] == {"page": 2, "per_page": 2}
    assert len(client.requests) == 2


def test_offset_mode_advances_by_records_read():
    client = ScriptedClient([FakeResponse(payload={"data": records(1, 2)}),
                             FakeResponse(payload={"data": records(3, 4)}),
                             FakeResponse(payload={"data": records(5)})])
    cfg = target(pagination={"type": "offset", "offset_param": "offset",
                             "limit_param": "limit", "size": 2})
    ids = [r["id"] for page in m.iter_pages(client, cfg) for r in page]
    assert ids == [1, 2, 3, 4, 5]
    assert [params["offset"] for _, params in client.requests] == [0, 2, 4]


def test_cursor_mode_follows_next_cursor():
    client = ScriptedClient([
        FakeResponse(payload={"items": records(1), "meta": {"next": "c2"}}),
        FakeResponse(payload={"items": records(2), "meta": {"next": None}}),
    ])
    cfg = target(records_path="items",
                 pagination={"type": "cursor", "cursor_param": "cursor",
                             "next_cursor_path": "meta.next"})
    ids = [r["id"] for page in m.iter_pages(client, cfg) for r in page]
    assert ids == [1, 2]
    assert client.requests[1][1] == {"cursor": "c2"}


def test_cursor_repeat_is_an_error():
    client = ScriptedClient([
        FakeResponse(payload={"items": records(1), "meta": {"next": "c"}}),
        FakeResponse(payload={"items": records(2), "meta": {"next": "c"}}),
    ])
    cfg = target(records_path="items",
                 pagination={"type": "cursor", "cursor_param": "cursor",
                             "next_cursor_path": "meta.next"})
    with pytest.raises(RuntimeError, match="cursor repeated"):
        list(m.iter_pages(client, cfg))


def test_link_header_mode_follows_rel_next():
    client = ScriptedClient([
        FakeResponse(payload={"data": records(1)},
                     headers={"Link": '<https://api.example.com/v1/items?page=2>; rel="next"'}),
        FakeResponse(payload={"data": records(2)}),
    ])
    cfg = target(pagination={"type": "link_header"})
    ids = [r["id"] for page in m.iter_pages(client, cfg) for r in page]
    assert ids == [1, 2]
    assert client.requests[1][0] == "https://api.example.com/v1/items?page=2"


def test_none_mode_reads_top_level_list_and_wraps_scalars():
    client = ScriptedClient([FakeResponse(payload=[{"id": 1}, "scalar"])])
    rows = [r for page in m.iter_pages(client, target(records_path="")) for r in page]
    assert rows == [{"id": 1}, {"value": "scalar"}]


def test_records_path_must_point_to_a_list():
    with pytest.raises(RuntimeError, match="records_path 'data' is not a list"):
        m.extract_records({"data": {"id": 1}}, "data", "/items")


# ------------------------------------------------------------------- HTTP / auth
def test_429_is_retried_then_succeeds():
    client, session = make_client([FakeResponse(429, headers={"Retry-After": "1"}),
                                   FakeResponse(200, {"ok": True})])
    assert client.get("/items").json() == {"ok": True}
    assert len(session.calls) == 2


def test_401_fails_without_retry():
    client, session = make_client([FakeResponse(401)])
    with pytest.raises(m.ApiHttpError) as info:
        client.get("/items")
    assert info.value.status == 401
    assert len(session.calls) == 1


def test_bearer_auth_header_is_sent():
    client, session = make_client([FakeResponse(200, {})],
                                  base_api(auth={"type": "bearer"}), secret="tok-123")
    client.get("/items")
    assert session.calls[0][1]["headers"]["Authorization"] == "Bearer tok-123"


def test_query_auth_param_is_sent():
    client, session = make_client([FakeResponse(200, {})],
                                  base_api(auth={"type": "query", "query_param": "api_key"}),
                                  secret="k")
    client.get("/items", {"page": 1})
    assert session.calls[0][1]["params"] == {"api_key": "k", "page": 1}


def test_auth_requires_secret():
    with pytest.raises(RuntimeError, match="api_secret"):
        make_client([], base_api(auth={"type": "bearer"}), secret="")


def test_next_link_to_another_host_is_refused():
    client, session = make_client([])
    with pytest.raises(RuntimeError, match="another host"):
        client.get("https://evil.example.org/steal")
    assert session.calls == []


def test_base_url_must_be_https():
    with pytest.raises(RuntimeError, match="https://"):
        make_client([], base_api(base_url="http://api.example.com"))


# -------------------------------------------------------------- write / staging
def test_replace_stages_in_batches_then_swaps():
    client = ScriptedClient([FakeResponse(payload={"data": records(1, 2, 3, 4, 5)})])
    store = FakeStore()
    result = m.run_target("users", target(table="api_users"), client, store,
                          flush_records=2, run_id="r1")
    assert result == (5, 5)
    assert store.loads == [("api_users_tmp", "overwrite", 1, 2),
                           ("api_users_tmp", "append", 2, 2),
                           ("api_users_tmp", "append", 3, 1)]
    assert store.swaps == [("api_users", "api_users_tmp")]


def test_replace_with_no_rows_keeps_the_existing_table():
    client = ScriptedClient([FakeResponse(payload={"data": []})])
    store = FakeStore()
    assert m.run_target("users", target(), client, store, flush_records=2, run_id="r1") == (0, 0)
    assert store.loads == []
    assert store.swaps == []


def test_append_writes_directly_to_the_table():
    client = ScriptedClient([FakeResponse(payload={"data": records(1, 2)})])
    store = FakeStore()
    m.run_target("posts", target(table="api_posts", write_mode="append"), client, store,
                 flush_records=10, run_id="r1")
    assert store.loads == [("api_posts", "append", 1, 2)]
    assert store.swaps == []


def test_dry_run_builds_rows_but_writes_nothing():
    client = ScriptedClient([FakeResponse(payload={"data": records(1, 2)})])
    assert m.run_target("users", target(), client, m.DryRunStore(),
                        flush_records=10, run_id="r1") == (2, 2)


# ------------------------------------------------------------- TD region / config
def test_td_endpoint_is_the_region_that_accepts_the_key():
    routes = {
        "https://api.treasuredata.com": FakeResponse(401),
        "https://api.treasuredata.co.jp": FakeResponse(200, {"tables": [{"name": "api_users"}]}),
    }
    endpoint = m.resolve_td_endpoint("key", "db_one", "auto", expect_tables=["api_users"],
                                     http=FakeHttp(routes))
    assert endpoint == "https://api.treasuredata.co.jp"


def test_td_endpoint_detects_a_table_from_another_account():
    routes = {"https://api.treasuredata.com": FakeResponse(200, {"tables": []})}
    with pytest.raises(RuntimeError, match="not visible"):
        m.resolve_td_endpoint("key", "db_one", "https://api.treasuredata.com",
                              expect_tables=["api_users"], http=FakeHttp(routes))


def test_redact_removes_secret_values(monkeypatch):
    monkeypatch.setenv("API_SECRET", "s3cr3t-value")
    assert "s3cr3t-value" not in m.redact("failed with s3cr3t-value")


def test_placeholder_database_is_rejected(monkeypatch):
    monkeypatch.setenv("TD_DATABASE", "your_database_name")
    monkeypatch.setenv("TD_API_KEY", "x")
    with pytest.raises(RuntimeError, match="td.database"):
        m.settings()


@pytest.mark.parametrize("bad", [
    {"enabled": True, "path": "items", "table": "api_items"},                 # path needs leading /
    {"enabled": "yes", "path": "/items", "table": "api_items"},               # enabled must be bool
    {"enabled": True, "path": "/items", "table": "Api-Items"},                # table name rule
    {"enabled": True, "path": "/items", "table": "api_items",
     "pagination": {"type": "cursor", "cursor_param": "c"}},                  # next_cursor_path missing
])
def test_invalid_targets_are_rejected(bad):
    with pytest.raises(RuntimeError):
        m.validate_target("x", bad)


def test_preflight_requires_an_enabled_target(monkeypatch):
    monkeypatch.setenv("TD_DATABASE", "db_one")
    monkeypatch.setenv("TD_API_KEY", "x")
    monkeypatch.setenv("WRITE_ENABLED", "false")
    with pytest.raises(RuntimeError, match="enabled"):
        m.preflight(targets={"users": {"enabled": False, "path": "/u", "table": "api_u"}},
                    api=base_api())
