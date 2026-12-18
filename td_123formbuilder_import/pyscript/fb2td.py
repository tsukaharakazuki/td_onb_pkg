"""123FormBuilder API v2 -> Treasure Data (v2 design).

Design summary
- preflight(): resolve the TD region the API key belongs to, confirm the database
  and the tables created by td_ddl> are visible with that key (same account),
  and confirm 123FormBuilder login. Fails fast with an actionable message.
- import_resource(resource):
    forms / groups / users : full snapshot -> <table>_tmp (overwrite) -> swap.
                             The previous snapshot remains in <table>_tmp.
    submissions            : incremental append by submission_id per form.
                             One form is written atomically (never half a form),
                             so a failed run resumes without duplicates.
- One failing form does not discard other forms. Failures are summarized and the
  task fails at the end (fail_on_partial_error: true).
- Fixed column schema per table. Every field is also kept in raw_json.

Only the libraries already installed in
treasuredata/customscript-python:3.12.11-td4 (requests, pandas, pytd) are used.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

TD_ENDPOINTS = (
    "https://api.treasuredata.com",        # US
    "https://api.treasuredata.co.jp",      # Tokyo
    "https://api.eu01.treasuredata.com",   # EU
    "https://api.ap02.treasuredata.com",   # Korea
)
FB_BASE_URLS = ("https://api.123formbuilder.com/v2", "https://eu-api.123formbuilder.com/v2")
RETRY_STATUSES = (429, 500, 502, 503, 504)
GET_ATTEMPTS = 4
MIN_PER_PAGE = 10  # persistent 5xx -> halve per_page down to this size
INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1

# column -> "int" | "str". Columns are written in this order with these types.
COMMON_COLUMNS = {"import_run_id": "str", "import_batch": "int", "extracted_at": "str"}
SCHEMAS = {
    "forms": {
        "form_id": "int", "name": "str", "group_id": "int", "user_id": "int",
        "created_by": "int", "active": "int", "active_date_from": "str",
        "active_date_to": "str", "active_days": "str", "submissions_count": "int",
        "submissions_count_month": "int", "latest_submission_id": "int",
        "latest_submission_date": "str", "fields_json": "str", "fields_error": "str",
        "raw_json": "str",
    },
    "groups": {
        "group_id": "int", "name": "str", "parent_id": "int", "webhook_url": "str",
        "forms_count": "int", "form_ids_json": "str", "forms_error": "str", "raw_json": "str",
    },
    "users": {
        "user_id": "int", "name": "str", "email": "str", "user_parent": "int", "admin": "int",
        "allow_create_form": "int", "allow_duplicate_form": "int", "allow_delete_form": "int",
        "permissions_json": "str", "raw_json": "str",
    },
    "submissions": {
        "submission_id": "int", "form_id": "int", "form_name": "str", "entry_id": "int",
        "submission_date": "str", "status": "int", "approved": "int", "deleted": "int",
        "payed": "int", "country": "str", "content_json": "str", "recipients_json": "str",
        "raw_json": "str",
    },
}
TABLES = {name: f"formbuilder_{name}" for name in SCHEMAS}


# --------------------------------------------------------------------------- utils
def log(message):
    print(message, flush=True)


def env(name, default=None, required=False):
    value = os.environ.get(name)
    if value is None or value == "":
        if required:
            raise RuntimeError(f"Missing required setting: {name}")
        return default
    return value


def env_bool(name, default):
    value = env(name)
    if value is None:
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def env_int(name, default, low, high):
    value = env(name)
    try:
        number = int(value) if value is not None else default
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None
    return max(low, min(high, number))


def redact(text):
    text = str(text)
    for name in ("TD_API_KEY", "FORMBUILDER_PASSWORD", "FORMBUILDER_USERNAME"):
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "[REDACTED]")
    text = re.sub(r"(?i)(JWT|password|passhash|username|email|apikey)=([^&\s]+)",
                  r"\1=[REDACTED]", text)
    return text[:1500]


def to_int(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if INT64_MIN <= value <= INT64_MAX else None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,18}\s*", value):
        return int(value)
    return None


def to_str(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def dumps(value):
    return None if value is None else json.dumps(value, ensure_ascii=False)


def settings():
    database = env("TD_DATABASE", required=True).strip()
    if database == "your_database_name" or not re.fullmatch(r"[a-z0-9_]{3,128}", database):
        raise RuntimeError("Set the real td.database in config/params.yml "
                           "(lowercase letters, digits, underscore)")
    base_url = env("FORMBUILDER_BASE_URL", FB_BASE_URLS[0]).strip().rstrip("/")
    if base_url not in FB_BASE_URLS:
        raise RuntimeError(f"formbuilder_base_url must be one of {FB_BASE_URLS}")
    mode = env("SUBMISSIONS_MODE", "incremental").strip().lower()
    if mode not in ("incremental", "full"):
        raise RuntimeError("submissions_mode must be incremental or full")
    return {
        "database": database,
        "td_api_key": env("TD_API_KEY", required=True),
        "td_api_server": env("TD_API_SERVER", "auto").strip(),
        "fb_username": env("FORMBUILDER_USERNAME", required=True),
        "fb_password": env("FORMBUILDER_PASSWORD", required=True),
        "fb_base_url": base_url,
        "per_page": env_int("PER_PAGE", 100, MIN_PER_PAGE, 1000),
        "flush_records": env_int("FLUSH_RECORDS", 20000, 1, 1000000),
        "submissions_mode": mode,
        "include_form_fields": env_bool("INCLUDE_FORM_FIELDS", True),
        "write_enabled": env_bool("WRITE_ENABLED", True),
        "fail_on_partial_error": env_bool("FAIL_ON_PARTIAL_ERROR", True),
    }


# ----------------------------------------------------------------------- TD region
def resolve_td_endpoint(api_key, database, configured, expect_tables=(), http=None):
    """Return the TD endpoint where this API key can see `database`.

    configured: "auto" or a host/URL. With "auto" every official region is probed.
    expect_tables: tables td_ddl> just created; seeing them proves the key belongs
    to the same TD account that runs this workflow.
    """
    if http is None:
        import requests as http
    if configured and configured.lower() != "auto":
        url = configured.rstrip("/")
        if not url.startswith("https://"):
            url = "https://" + url.split("://")[-1]
        if url not in TD_ENDPOINTS:
            raise RuntimeError(f"td_api_server must be auto or one of {TD_ENDPOINTS}")
        candidates = (url,)
    else:
        candidates = TD_ENDPOINTS
    notes = []
    for url in candidates:
        try:
            response = http.get(f"{url}/v3/table/list/{database}", timeout=(10, 60),
                                headers={"Authorization": f"TD1 {api_key}"})
        except Exception as exc:  # network error on one region must not stop probing
            notes.append(f"{url}: {type(exc).__name__}")
            continue
        if response.status_code == 200:
            names = {t.get("name") for t in response.json().get("tables", [])}
            missing = [t for t in expect_tables if t not in names]
            if missing:
                raise RuntimeError(
                    f"TD API key works on {url} and database '{database}' exists, but "
                    f"tables {missing} created by td_ddl> are not visible. The secret "
                    "td.apikey probably belongs to a different TD account than the one "
                    "running this workflow.")
            log(f"TD_ENDPOINT {url} (database '{database}' found)")
            return url
        notes.append(f"{url}: HTTP {response.status_code}")
    raise RuntimeError(
        "No TD region accepted the API key for database "
        f"'{database}' ({'; '.join(notes)}). 401 = key invalid for that region, "
        "404 = database does not exist in that account. Check secret td.apikey "
        "(master or write-capable key of THIS account) and td.database.")


# --------------------------------------------------------------- 123FormBuilder API
class ApiHttpError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class FormBuilderClient:
    def __init__(self, username, password, base_url, per_page=100, session=None, sleep=time.sleep):
        if session is None:
            import requests
            session = requests.Session()
        self.session, self.sleep = session, sleep
        self.username, self.password = username, password
        self.base_url, self.per_page = base_url, per_page
        self.token = None
        self.calls = 0
        self.login()

    def _send(self, method, endpoint, params):
        self.calls += 1
        try:
            return self.session.request(method, f"{self.base_url}/{endpoint}", params=params,
                                        timeout=(10, 120), allow_redirects=False)
        except Exception as exc:  # do not leak credential-bearing URLs
            raise ConnectionError(f"123FormBuilder {endpoint}: {type(exc).__name__}") from None

    @staticmethod
    def _payload(response, endpoint):
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError(f"123FormBuilder {endpoint}: response is not JSON") from None
        if not isinstance(payload, dict):
            raise RuntimeError(f"123FormBuilder {endpoint}: unexpected response")
        error = payload.get("error")
        if isinstance(error, dict):
            raise RuntimeError(f"123FormBuilder {endpoint}: API error "
                               f"{error.get('status_code')} {redact(error.get('message'))}")
        code = payload.get("status_code")
        if code is not None and str(code) not in ("200", "201"):
            raise RuntimeError(f"123FormBuilder {endpoint}: API status_code={code}")
        return payload

    def login(self):
        # Not retried: repeated failed logins may lock the account.
        response = self._send("POST", "token", {"username": self.username, "password": self.password})
        if response.status_code != 200:
            raise RuntimeError(f"123FormBuilder login failed: HTTP {response.status_code}. "
                               "Check formbuilder_username / formbuilder_password and the "
                               "EU/US API URL.")
        token = self._payload(response, "token").get("token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("123FormBuilder login response has no token")
        self.token = token
        log("FB_LOGIN ok")

    def get(self, endpoint, **params):
        relogged = False
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._send("GET", endpoint, {**params, "JWT": self.token})
            except ConnectionError as exc:
                if attempt >= GET_ATTEMPTS:
                    raise RuntimeError(str(exc)) from None
                self.sleep(2 ** attempt)
                continue
            status = response.status_code
            if status == 401 and not relogged:
                log(f"FB_TOKEN expired on {endpoint}; logging in again")
                self.login()
                relogged = True
                continue
            if status in RETRY_STATUSES and attempt < GET_ATTEMPTS:
                retry_after = response.headers.get("Retry-After")
                try:
                    wait = min(float(retry_after), 60.0) if retry_after else 2.0 ** attempt
                except ValueError:
                    wait = 2.0 ** attempt
                where = f" page={params.get('page')} per_page={params.get('per_page')}" \
                    if "page" in params else ""
                log(f"FB_RETRY {endpoint}{where} HTTP {status} wait={wait:.0f}s "
                    f"({attempt}/{GET_ATTEMPTS - 1})")
                self.sleep(wait)
                continue
            if not 200 <= status < 300:
                raise ApiHttpError(f"123FormBuilder {endpoint}: HTTP {status}", status)
            return self._payload(response, endpoint)

    def pages(self, endpoint, **params):
        """Yield list pages. Stops on total_pages, an empty/short page, or a repeated page.

        Some accounts return HTTP 500 for large pages (e.g. forms with per_page=1000).
        On a persistent 5xx the page size is halved and reading resumes at the same
        offset; records already yielded are skipped by id.
        """
        page, size, seen = 1, self.per_page, set()
        while True:
            try:
                payload = self.get(endpoint, page=page, per_page=size, **params)
            except ApiHttpError as exc:
                if exc.status < 500 or size <= MIN_PER_PAGE:
                    raise
                offset = (page - 1) * size
                size = max(MIN_PER_PAGE, size // 2)
                page = offset // size + 1
                self.per_page = min(self.per_page, size)  # later endpoints start smaller
                log(f"FB_PAGE_SIZE {endpoint}: HTTP {exc.status}; retry with per_page={size} page={page}")
                continue
            data = payload.get("data")
            if data is None or data == {}:
                data = []
            if not isinstance(data, list):
                raise RuntimeError(f"123FormBuilder {endpoint}: expected a list in data")
            items = [item for item in data if isinstance(item, dict)]
            ids = [str(item.get("id")) for item in items]
            fresh = [item for item, key in zip(items, ids) if item.get("id") is None or key not in seen]
            if items and not fresh:
                log(f"FB_WARN {endpoint}: page {page} has only already-read records; stopping")
                return
            seen.update(ids)
            if fresh:
                yield fresh
            pagination = (payload.get("meta") or {}).get("pagination") or {}
            total_pages = to_int(pagination.get("total_pages"))
            if not items:
                return
            if total_pages is not None:
                if page >= total_pages:
                    return
            elif len(items) < size:
                return
            if page >= 100000:
                raise RuntimeError(f"123FormBuilder {endpoint}: pagination safety limit")
            page += 1

    def items(self, endpoint, **params):
        for items in self.pages(endpoint, **params):
            yield from items

    def data(self, endpoint):
        return self.get(endpoint).get("data")


# --------------------------------------------------------------------- row mapping
def form_row(form, fields=None, fields_error=None):
    latest = form.get("latest_submission") if isinstance(form.get("latest_submission"), dict) else {}
    return {
        "form_id": form.get("id"), "name": form.get("name"), "group_id": form.get("group_id"),
        "user_id": form.get("user_id"), "created_by": form.get("created_by"),
        "active": form.get("active"), "active_date_from": form.get("active_date_from"),
        "active_date_to": form.get("active_date_to"), "active_days": form.get("active_days"),
        "submissions_count": form.get("submissions_count"),
        "submissions_count_month": form.get("submissions_count_month"),
        "latest_submission_id": latest.get("id"), "latest_submission_date": latest.get("date"),
        "fields_json": dumps(fields), "fields_error": fields_error, "raw_json": dumps(form),
    }


def extract_controls(data):
    """forms/{id}/fields -> list of controls (Swagger: data.controls.data)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("controls", "fields"):
            value = data.get(key)
            if isinstance(value, dict):
                value = value.get("data")
            if isinstance(value, list):
                return value
    raise ValueError("unexpected fields response shape")


def group_row(group, forms=None, forms_error=None):
    form_ids = None if forms is None else [f.get("id") for f in forms if isinstance(f, dict)]
    return {
        "group_id": group.get("id"), "name": group.get("name"), "parent_id": group.get("parent_id"),
        "webhook_url": group.get("webhook_url"),
        "forms_count": None if form_ids is None else len(form_ids),
        "form_ids_json": dumps(form_ids), "forms_error": forms_error, "raw_json": dumps(group),
    }


def user_row(user):
    return {
        "user_id": user.get("id"), "name": user.get("name"), "email": user.get("email"),
        "user_parent": user.get("user_parent"), "admin": user.get("admin"),
        "allow_create_form": user.get("allow_create_form"),
        "allow_duplicate_form": user.get("allow_duplicate_form"),
        "allow_delete_form": user.get("allow_delete_form"),
        "permissions_json": dumps(user.get("permissions")), "raw_json": dumps(user),
    }


def submission_row(form, submission):
    content = submission.get("content")
    return {
        "submission_id": submission.get("id"), "form_id": form.get("id"),
        "form_name": form.get("name"), "entry_id": submission.get("entry_id"),
        "submission_date": submission.get("date"), "status": submission.get("status"),
        "approved": submission.get("approved"), "deleted": submission.get("deleted"),
        "payed": submission.get("payed"), "country": submission.get("country"),
        "content_json": content if isinstance(content, str) else dumps(content),
        "recipients_json": dumps(submission.get("recipients")), "raw_json": dumps(submission),
    }


def build_dataframe(resource, rows, run_id, batch, imported_at):
    import pandas as pd
    schema = {**SCHEMAS[resource], **COMMON_COLUMNS}
    extracted_at = datetime.fromtimestamp(imported_at, timezone.utc).isoformat()
    common = {"import_run_id": run_id, "import_batch": batch, "extracted_at": extracted_at}
    columns = {}
    for name, kind in schema.items():
        values = [common[name] if name in common else row.get(name) for row in rows]
        if kind == "int":
            columns[name] = pd.Series([to_int(v) for v in values], dtype="Int64")
        else:
            columns[name] = pd.Series([to_str(v) for v in values], dtype=object)
    columns["time"] = pd.Series([imported_at] * len(rows), dtype="int64")
    return pd.DataFrame(columns)


# ------------------------------------------------------------------------ TD writer
class TdWriter:
    def __init__(self, api_key, endpoint, database, run_id, client=None):
        if client is None:
            import pytd
            client = pytd.Client(apikey=api_key, endpoint=endpoint, database=database)
        self.client, self.database, self.run_id = client, database, run_id
        self.batch = 0

    def _count(self, table, batch):
        sql = (f'SELECT COUNT(1) FROM "{self.database}"."{table}" '
               f"WHERE import_run_id = '{self.run_id}' AND import_batch = {batch}")
        for attempt in range(3):
            loaded = int(self.client.query(sql, engine="presto")["data"][0][0])
            if loaded or attempt == 2:
                return loaded
            time.sleep(10)
        return 0

    def _load(self, resource, rows, table, if_exists):
        self.batch += 1
        frame = build_dataframe(resource, rows, self.run_id, self.batch, int(time.time()))
        log(f"TD_WRITE_START {self.database}.{table} rows={len(frame)} batch={self.batch} mode={if_exists}")
        self.client.load_table_from_dataframe(frame, f"{self.database}.{table}",
                                              writer="bulk_import", if_exists=if_exists,
                                              fmt="msgpack")
        loaded = self._count(table, self.batch)
        if loaded != len(frame):
            raise RuntimeError(
                f"TD verification mismatch {self.database}.{table}: expected={len(frame)} "
                f"actual={loaded} run_id={self.run_id} batch={self.batch}. Rows may have been "
                "rejected because of a column type conflict with existing data.")
        log(f"TD_WRITE_OK {self.database}.{table} rows={loaded} batch={self.batch}")
        return loaded

    def append(self, resource, rows):
        return self._load(resource, rows, TABLES[resource], "append") if rows else 0

    def replace(self, resource, rows):
        table, tmp = TABLES[resource], f"{TABLES[resource]}_tmp"
        loaded = self._load(resource, rows, tmp, "overwrite")
        self.client.api_client.swap_table(self.database, table, tmp)
        log(f"TD_SWAP {table} <-> {tmp} (previous snapshot kept in {tmp})")
        return loaded

    def submission_state(self):
        """form_id -> max submission_id already stored (incremental cursor)."""
        table = TABLES["submissions"]
        schema = self.client.api_client.table(self.database, table).schema
        names = {column[0] for column in schema}
        if not {"form_id", "submission_id"} <= names:
            return {}
        sql = (f'SELECT CAST(form_id AS VARCHAR), MAX(TRY_CAST(submission_id AS BIGINT)) '
               f'FROM "{self.database}"."{table}" GROUP BY 1')
        result = self.client.query(sql, engine="presto")
        return {str(form_id): int(max_id) for form_id, max_id in result["data"]
                if form_id is not None and max_id is not None}

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass


class DryRunWriter:
    """write_enabled: false -> fetch only, log what would be written."""

    def __init__(self):
        self.written = {}

    def _log(self, resource, rows, mode):
        self.written[resource] = self.written.get(resource, 0) + len(rows)
        log(f"DRY_RUN {TABLES[resource]} rows={len(rows)} mode={mode} (not written)")
        return len(rows)

    def append(self, resource, rows):
        return self._log(resource, rows, "append") if rows else 0

    def replace(self, resource, rows):
        return self._log(resource, rows, "replace")

    def submission_state(self):
        return {}

    def close(self):
        pass


# ------------------------------------------------------------------------ importers
def import_forms(fb, writer, cfg, failures):
    rows = []
    for form in fb.items("forms"):
        fields, error = None, None
        if cfg["include_form_fields"]:
            try:
                fields = extract_controls(fb.data(f"forms/{form.get('id')}/fields"))
            except Exception as exc:
                error = redact(exc)
                failures.append(f"form {form.get('id')} fields: {error}")
        rows.append(form_row(form, fields, error))
    return rows, writer.replace("forms", rows) if rows else 0


def import_groups(fb, writer, cfg, failures):
    rows = []
    for group in fb.items("groups"):
        forms, error = None, None
        try:
            data = fb.data(f"groups/{group.get('id')}/forms")
            forms = data.get("forms") if isinstance(data, dict) else data
            if not isinstance(forms, list):
                raise ValueError("unexpected groups/{id}/forms response shape")
        except Exception as exc:
            error = redact(exc)
            failures.append(f"group {group.get('id')} forms: {error}")
        rows.append(group_row(group, forms, error))
    return rows, writer.replace("groups", rows) if rows else 0


def import_users(fb, writer, cfg, failures):
    rows = [user_row(user) for user in fb.items("users")]
    return rows, writer.replace("users", rows) if rows else 0


def fetch_form_submissions(fb, form, since, params):
    rows = []
    for submission in fb.items(f"forms/{form.get('id')}/submissions", **params):
        sid = to_int(submission.get("id"))
        if since is not None and sid is not None and sid <= since:
            continue
        rows.append(submission_row(form, submission))
    return rows


def import_submissions(fb, writer, cfg, failures):
    state = writer.submission_state() if cfg["submissions_mode"] == "incremental" else {}
    if cfg["submissions_mode"] == "incremental":
        log(f"FB_SUBMISSIONS incremental; {len(state)} forms already have a cursor")
    buffer, total_rows, written, forms_seen = [], 0, 0, 0
    for form in fb.items("forms"):
        forms_seen += 1
        form_id = form.get("id")
        since = state.get(str(form_id))
        latest = form.get("latest_submission") if isinstance(form.get("latest_submission"), dict) else {}
        latest_id = to_int(latest.get("id"))
        if to_int(form.get("submissions_count")) == 0 or (
                since is not None and latest_id is not None and latest_id <= since):
            continue  # nothing new; saves API calls
        params = {"start_submission_id": since} if since is not None else {}
        try:
            try:
                form_rows = fetch_form_submissions(fb, form, since, params)
            except RuntimeError as exc:
                if not params or "HTTP 400" not in str(exc):
                    raise
                # start_submission_id rejected: fall back to a full read + local filter.
                form_rows = fetch_form_submissions(fb, form, since, {})
        except Exception as exc:
            failures.append(f"form {form_id} submissions: {redact(exc)}")
            continue  # keep other forms; this form retries from its cursor next run
        log(f"FB_FORM {form_id} new_submissions={len(form_rows)}")
        buffer.extend(form_rows)
        total_rows += len(form_rows)
        if len(buffer) >= cfg["flush_records"]:
            written += writer.append("submissions", buffer)
            buffer = []
    if buffer:
        written += writer.append("submissions", buffer)
    log(f"FB_SUBMISSIONS forms_seen={forms_seen} new_rows={total_rows}")
    return [None] * total_rows, written


IMPORTERS = {"forms": import_forms, "groups": import_groups,
             "users": import_users, "submissions": import_submissions}


# ---------------------------------------------------------------------- entrypoints
def preflight():
    """Fail fast: TD region/account/database + 123FormBuilder login."""
    try:
        cfg = settings()
        endpoint = resolve_td_endpoint(cfg["td_api_key"], cfg["database"], cfg["td_api_server"],
                                       expect_tables=tuple(TABLES.values()))
        fb = FormBuilderClient(cfg["fb_username"], cfg["fb_password"], cfg["fb_base_url"], per_page=1)
        first = fb.get("forms", page=1, per_page=1)
        total = ((first.get("meta") or {}).get("pagination") or {}).get("total")
        log(f"PREFLIGHT_OK td_endpoint={endpoint} forms_total={total} "
            f"write_enabled={cfg['write_enabled']}")
    except Exception as exc:
        log(f"PREFLIGHT_FAILED {redact(exc)}")
        raise RuntimeError(redact(exc)) from None
    return endpoint


def import_resource(resource, fb_client=None, writer=None):
    if resource not in IMPORTERS:
        raise RuntimeError(f"unknown resource: {resource}")
    failures = []
    run_id = uuid4().hex
    try:
        cfg = settings()
        if writer is None:
            if cfg["write_enabled"]:
                endpoint = resolve_td_endpoint(cfg["td_api_key"], cfg["database"],
                                               cfg["td_api_server"], expect_tables=(TABLES[resource],))
                writer = TdWriter(cfg["td_api_key"], endpoint, cfg["database"], run_id)
            else:
                writer = DryRunWriter()
        fb = fb_client or FormBuilderClient(cfg["fb_username"], cfg["fb_password"],
                                            cfg["fb_base_url"], per_page=cfg["per_page"])
        log(f"IMPORT_START resource={resource} table={cfg['database']}.{TABLES[resource]} run_id={run_id}")
        try:
            rows, written = IMPORTERS[resource](fb, writer, cfg, failures)
        finally:
            writer.close()
        if not rows:
            log(f"IMPORT_EMPTY resource={resource}: API returned 0 records "
                "(table left unchanged). Check the API user's permissions if this is unexpected.")
        log(f"IMPORT_DONE resource={resource} fetched={len(rows)} written={written} "
            f"failures={len(failures)} api_calls={fb.calls} run_id={run_id}")
    except Exception as exc:
        log(f"IMPORT_FAILED resource={resource} run_id={run_id} {redact(exc)}")
        raise RuntimeError(redact(exc)) from None
    if failures:
        for line in failures[:50]:
            log(f"IMPORT_PARTIAL_ERROR {line}")
        if cfg["fail_on_partial_error"]:
            raise RuntimeError(f"{len(failures)} item(s) failed for {resource}; other data was "
                               "written. See IMPORT_PARTIAL_ERROR lines.")
    return written


if __name__ == "__main__":
    import_resource(sys.argv[1] if len(sys.argv) > 1 else "forms")
