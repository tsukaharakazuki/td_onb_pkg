"""Offline tests: fake 123FormBuilder HTTP + fake TD writer. No network."""
import gzip
import os
import sys
import tempfile

import msgpack
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pyscript import fb2td  # noqa: E402


class Resp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code, self._payload, self.headers = status, payload, headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def page(items, current, total_pages):
    return {"data": items, "meta": {"pagination": {"total": 0, "current_page": current,
                                                   "total_pages": total_pages}}}


class FakeSession:
    """Routes by endpoint; `routes` values: callable(params) -> Resp."""

    def __init__(self, routes):
        self.routes, self.log = routes, []

    def request(self, method, url, params=None, **_):
        endpoint = url.split("/v2/", 1)[1]
        self.log.append((method, endpoint, dict(params or {})))
        if endpoint == "token":
            return Resp(200, {"token": "T1", "status_code": 200})
        return self.routes[endpoint](params or {})


class FakeWriter:
    def __init__(self, state=None):
        self.appended, self.replaced, self.state = [], {}, state or {}

    def append(self, resource, rows):
        if rows:
            self.appended.append(list(rows))
        return len(rows)

    def replace(self, resource, rows):
        self.replaced[resource] = list(rows)
        return len(rows)

    def submission_state(self):
        return dict(self.state)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def base_env(monkeypatch):
    for key, value in {"TD_DATABASE": "my_db", "TD_API_KEY": "1/abc", "FORMBUILDER_USERNAME": "u",
                       "FORMBUILDER_PASSWORD": " p ", "FORMBUILDER_BASE_URL":
                       "https://api.123formbuilder.com/v2"}.items():
        monkeypatch.setenv(key, value)


def client(routes, per_page=2):
    return fb2td.FormBuilderClient("u", " p ", "https://api.123formbuilder.com/v2",
                                   per_page=per_page, session=FakeSession(routes), sleep=lambda s: None)


FORMS = [{"id": 1, "name": "A", "submissions_count": 3, "latest_submission": {"id": 12}},
         {"id": 2, "name": "B", "submissions_count": 0},
         {"id": 3, "name": "C", "submissions_count": 1, "latest_submission": {"id": 30}}]


def forms_route(params):
    p = int(params.get("page", 1))
    return Resp(200, page(FORMS[(p - 1) * 2:p * 2], p, 2))


def test_password_sent_byte_for_byte_and_jwt_used():
    fb = client({"forms": forms_route})
    list(fb.items("forms"))
    assert fb.session.log[0] == ("POST", "token", {"username": "u", "password": " p "})
    assert all(call[2].get("JWT") == "T1" for call in fb.session.log[1:])


def test_pagination_follows_total_pages():
    fb = client({"forms": forms_route})
    assert [f["id"] for f in fb.items("forms")] == [1, 2, 3]


def test_pagination_without_meta_stops_on_short_page_and_repeated_page():
    data = [{"id": 1}, {"id": 2}]
    fb = client({"x": lambda p: Resp(200, {"data": data})})  # server ignores page
    assert [i["id"] for i in fb.items("x")] == [1, 2]
    fb2 = client({"y": lambda p: Resp(200, {"data": [{"id": 9}]})})
    assert [i["id"] for i in fb2.items("y")] == [9]


def test_empty_collection_is_not_an_error():
    fb = client({"groups": lambda p: Resp(200, {"data": [], "meta": {"pagination": {"total": 0}}})})
    rows, written = fb2td.import_groups(fb, FakeWriter(), {}, [])
    assert rows == [] and written == 0


def test_401_relogin_then_success():
    calls = {"n": 0}

    def route(params):
        calls["n"] += 1
        return Resp(401, {"error": {"message": "expired"}}) if calls["n"] == 1 else Resp(200, page([{"id": 5}], 1, 1))
    fb = client({"users": route})
    assert [u["id"] for u in fb.items("users")] == [5]
    assert [c[1] for c in fb.session.log].count("token") == 2


def test_retry_on_429_then_fail_with_status():
    fb = client({"forms": lambda p: Resp(429, headers={"Retry-After": "1"})})
    with pytest.raises(RuntimeError, match="HTTP 429"):
        list(fb.items("forms"))


def test_submissions_incremental_skips_known_and_isolates_failed_form():
    def subs1(params):
        assert params["start_submission_id"] == 10
        return Resp(200, page([{"id": 10}, {"id": 11, "content": {"q": "a"}}, {"id": 12}][:3], 1, 1))
    routes = {"forms": forms_route, "forms/1/submissions": subs1,
              "forms/3/submissions": lambda p: Resp(403, {"error": {"message": "denied"}})}
    fb = client(routes, per_page=1000)
    writer, failures = FakeWriter(state={"1": 10}), []
    cfg = {"submissions_mode": "incremental", "flush_records": 1000}
    rows, written = fb2td.import_submissions(fb, writer, cfg, failures)
    assert written == 2
    assert [r["submission_id"] for r in writer.appended[0]] == [11, 12]
    assert writer.appended[0][0]["content_json"] == '{"q": "a"}'
    assert len(failures) == 1 and "form 3" in failures[0]
    # form 2 has submissions_count 0 -> no API call
    assert not any(c[1] == "forms/2/submissions" for c in fb.session.log)


def test_submissions_skip_form_when_latest_not_newer():
    routes = {"forms": forms_route}
    fb = client(routes, per_page=1000)
    writer = FakeWriter(state={"1": 12, "3": 30})
    rows, written = fb2td.import_submissions(fb, writer, {"submissions_mode": "incremental",
                                                          "flush_records": 10}, [])
    assert written == 0 and writer.appended == []


def test_start_submission_id_400_falls_back_to_full_read():
    def subs(params):
        if "start_submission_id" in params:
            return Resp(400, {"error": {"message": "bad"}})
        return Resp(200, page([{"id": 9}, {"id": 11}], 1, 1))
    fb = client({"forms": lambda p: Resp(200, page([FORMS[0]], 1, 1)), "forms/1/submissions": subs}, 1000)
    writer = FakeWriter(state={"1": 10})
    fb2td.import_submissions(fb, writer, {"submissions_mode": "incremental", "flush_records": 10}, [])
    assert [r["submission_id"] for r in writer.appended[0]] == [11]


def test_forms_fields_failure_keeps_form_row():
    routes = {"forms": lambda p: Resp(200, page([{"id": 1, "name": "A"}], 1, 1)),
              "forms/1/fields": lambda p: Resp(403, {"error": {"message": "no"}})}
    fb, writer, failures = client(routes), FakeWriter(), []
    fb2td.import_forms(fb, writer, {"include_form_fields": True}, failures)
    assert writer.replaced["forms"][0]["form_id"] == 1
    assert writer.replaced["forms"][0]["fields_error"]
    assert failures


def test_extract_controls_swagger_shape():
    assert fb2td.extract_controls({"controls": {"data": [{"id": 1}]}}) == [{"id": 1}]


def test_dataframe_types_survive_pytd_msgpack():
    from pytd.writer import BulkImportWriter, _cast_dtypes, _replace_pd_na
    rows = [fb2td.submission_row({"id": 1, "name": "A"}, {"id": 2 ** 40, "status": None, "country": "JP"}),
            fb2td.submission_row({"id": "1", "name": None}, {"id": "7", "status": True, "content": "{}"})]
    df = fb2td.build_dataframe("submissions", rows, "run", 1, 1700000000)
    _cast_dtypes(df)
    _replace_pd_na(df)
    records = df.to_dict(orient="records")
    with tempfile.NamedTemporaryFile(suffix=".gz") as fp:
        BulkImportWriter.__new__(BulkImportWriter)._write_msgpack_stream(records, fp)
        fp.seek(0)
        out = list(msgpack.Unpacker(gzip.GzipFile(fileobj=fp)))
    assert out[0]["submission_id"] == 2 ** 40 and out[0]["status"] is None
    assert out[1]["submission_id"] == 7 and out[1]["form_id"] == 1 and out[1]["status"] == 1
    assert out[1]["form_name"] is None and out[0]["import_batch"] == 1 and out[0]["time"] == 1700000000


class Http:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, **_):
        self.calls.append(url)
        for prefix, resp in self.answers.items():
            if url.startswith(prefix):
                return resp
        return Resp(401, {})


def test_region_auto_detects_tokyo():
    http = Http({"https://api.treasuredata.co.jp": Resp(200, {"tables": [{"name": "formbuilder_forms"}]})})
    assert fb2td.resolve_td_endpoint("k", "my_db", "auto", ("formbuilder_forms",), http) == \
        "https://api.treasuredata.co.jp"


def test_region_key_from_other_account_is_detected():
    http = Http({"https://api.treasuredata.com": Resp(200, {"tables": []})})
    with pytest.raises(RuntimeError, match="different TD account"):
        fb2td.resolve_td_endpoint("k", "my_db", "auto", ("formbuilder_forms",), http)


def test_region_all_fail_message():
    with pytest.raises(RuntimeError, match="No TD region accepted"):
        fb2td.resolve_td_endpoint("k", "my_db", "auto", (), Http({}))


def test_placeholder_database_rejected(monkeypatch):
    monkeypatch.setenv("TD_DATABASE", "your_database_name")
    with pytest.raises(RuntimeError, match="td.database"):
        fb2td.settings()


def test_dry_run_writes_nothing(monkeypatch):
    monkeypatch.setenv("WRITE_ENABLED", "false")
    fb = client({"users": lambda p: Resp(200, page([{"id": 1}, {"id": 2}], 1, 1))})
    writer = fb2td.DryRunWriter()
    assert fb2td.import_resource("users", fb_client=fb, writer=writer) == 2
    assert writer.written == {"users": 2}


def test_partial_error_fails_task_after_writing(monkeypatch):
    routes = {"forms": lambda p: Resp(200, page([{"id": 1}], 1, 1)),
              "forms/1/fields": lambda p: Resp(500)}
    writer = FakeWriter()
    with pytest.raises(RuntimeError, match="1 item"):
        fb2td.import_resource("forms", fb_client=client(routes), writer=writer)
    assert len(writer.replaced["forms"]) == 1


def test_secrets_redacted(monkeypatch):
    monkeypatch.setenv("FORMBUILDER_PASSWORD", "s3cret")
    assert "s3cret" not in fb2td.redact("x s3cret y JWT=abc")
    assert "abc" not in fb2td.redact("JWT=abc")


def test_persistent_500_on_large_page_halves_per_page_and_reads_all():
    """Reproduces the field failure: GET /forms with a large per_page -> HTTP 500."""
    all_forms = [{"id": i} for i in range(1, 402)]  # 401 forms

    def route(params):
        size, p = int(params["per_page"]), int(params["page"])
        if size >= 100:
            return Resp(500)
        chunk = all_forms[(p - 1) * size:p * size]
        return Resp(200, page(chunk, p, -(-len(all_forms) // size)))
    fb = client({"forms": route}, per_page=1000)
    ids = [f["id"] for f in fb.items("forms")]
    assert ids == list(range(1, 402))
    assert fb.per_page < 100


def test_500_mid_pagination_resumes_without_duplicates_or_gaps():
    all_items = [{"id": i} for i in range(1, 101)]
    state = {"failed": False}

    def route(params):
        size, p = int(params["per_page"]), int(params["page"])
        if size == 25 and p == 3 and not state["failed"]:
            state["failed"] = True
        if size == 25 and p >= 3:
            return Resp(500)
        chunk = all_items[(p - 1) * size:p * size]
        return Resp(200, page(chunk, p, -(-len(all_items) // size)))
    fb = client({"x": route}, per_page=25)
    assert [i["id"] for i in fb.items("x")] == list(range(1, 101))


def test_4xx_is_not_page_size_retried():
    fb = client({"forms": lambda p: Resp(403, {"error": {"message": "no"}})}, per_page=100)
    with pytest.raises(RuntimeError, match="403"):
        list(fb.items("forms"))
    assert sum(1 for c in fb.session.log if c[1] == "forms") == 1
