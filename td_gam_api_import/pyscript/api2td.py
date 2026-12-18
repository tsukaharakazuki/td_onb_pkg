"""Generic REST API (JSON, GET) -> Treasure Data importer (api2td).

Called from td_gam_api_import.dig through py>:
- preflight(targets, api): checks the TD region and database for this workflow's account,
  reads the first page of every enabled target, and logs column names and counts only.
- import_target(target_name, target, api): reads all pages of one target and writes them
  to Treasure Data. write_mode "replace" swaps in a new snapshot; "append" adds rows each run.

Design
- Every column is text, except the `time` column (int). Mixed types across runs therefore do
  not break imports. Cast in SQL with TRY_CAST when a number is needed.
- Nested objects are flattened (up to MAX_FLATTEN_DEPTH, joined with "_"). Lists and deeper
  objects become JSON text. The whole record is also kept in `raw_json`.
- Values from the API are never logged. Logs contain counts, column names and HTTP status codes.

Only libraries preinstalled in treasuredata/customscript-python:3.12.11-td4 are used
(requests, pandas, pytd).
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
from uuid import uuid4

TD_ENDPOINTS = (
    "https://api.treasuredata.com",       # US
    "https://api.treasuredata.co.jp",     # Tokyo
    "https://api.eu01.treasuredata.com",  # EU
    "https://api.ap02.treasuredata.com",  # Korea
)
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 4
MAX_FLATTEN_DEPTH = 3
MAX_COLUMN_LENGTH = 64
MAX_PAGES = 10000
AUTH_TYPES = ("none", "bearer", "header", "query", "basic")
PAGINATION_TYPES = ("none", "page", "offset", "cursor", "link_header")
WRITE_MODES = ("replace", "append")
# Columns this workflow writes itself. Source fields with the same name are renamed src_<name>.
META_COLUMNS = ("import_run_id", "import_batch", "extracted_at", "target_name")
RESERVED_COLUMNS = ("time", "raw_json") + META_COLUMNS
SECRET_ENV_NAMES = ("API_SECRET", "TD_API_KEY")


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
    for name in SECRET_ENV_NAMES:
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "[REDACTED]")
    return text[:1000]


def settings():
    database = env("TD_DATABASE", required=True).strip()
    if database == "your_database_name" or not re.fullmatch(r"[a-z0-9_]{3,128}", database):
        raise RuntimeError("Set td.database in config/params.yml to a real database name "
                           "(lowercase letters, digits and underscore)")
    return {
        "database": database,
        "td_api_key": env("TD_API_KEY", required=True),
        "td_api_server": env("TD_API_SERVER", "auto").strip(),
        "write_enabled": env_bool("WRITE_ENABLED", True),
        "flush_records": env_int("FLUSH_RECORDS", 20000, 1, 1000000),
    }


def api_secret():
    return env("API_SECRET", "")


# ---------------------------------------------------------------- config validation
def validate_api(api):
    if not isinstance(api, dict):
        raise RuntimeError("api must be a map in config/params.yml")
    base_url = str(api.get("base_url") or "").strip().rstrip("/")
    if not base_url.startswith("https://") or len(base_url) <= len("https://"):
        raise RuntimeError("api.base_url must be an https:// URL")
    auth = api.get("auth") or {}
    kind = auth.get("type", "none")
    if kind not in AUTH_TYPES:
        raise RuntimeError(f"api.auth.type must be one of {AUTH_TYPES}")
    if kind == "header" and not auth.get("header_name"):
        raise RuntimeError("api.auth.header_name is required when api.auth.type is header")
    if kind == "query" and not auth.get("query_param"):
        raise RuntimeError("api.auth.query_param is required when api.auth.type is query")
    return base_url


def target_table(target_name, target):
    table = str(target.get("table") or "")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,100}", table):
        raise RuntimeError(f"targets.{target_name}.table must be a lowercase name "
                           "(letters, digits and underscore)")
    return table


def validate_target(target_name, target):
    if not isinstance(target, dict):
        raise RuntimeError(f"targets.{target_name} must be a map")
    if not isinstance(target.get("enabled"), bool):
        raise RuntimeError(f"targets.{target_name}.enabled must be true or false")
    if not str(target.get("path") or "").startswith("/"):
        raise RuntimeError(f"targets.{target_name}.path must start with / "
                           "(it is appended to api.base_url)")
    if target.get("write_mode", "replace") not in WRITE_MODES:
        raise RuntimeError(f"targets.{target_name}.write_mode must be one of {WRITE_MODES}")
    pagination = target.get("pagination") or {}
    kind = pagination.get("type", "none")
    if kind not in PAGINATION_TYPES:
        raise RuntimeError(f"targets.{target_name}.pagination.type must be one of {PAGINATION_TYPES}")
    needed = {"page": ("page_param",), "offset": ("offset_param",),
              "cursor": ("cursor_param", "next_cursor_path")}
    for key in needed.get(kind, ()):
        if not pagination.get(key):
            raise RuntimeError(f"targets.{target_name}.pagination.{key} is required for type {kind}")
    target_table(target_name, target)


# ---------------------------------------------------------------------- TD region
def resolve_td_endpoint(api_key, database, configured, expect_tables=(), http=None):
    """Return the TD endpoint where this API key can see `database`.

    configured: "auto" or one of TD_ENDPOINTS. With "auto" every official region is probed.
    expect_tables: tables td_ddl> just created. Seeing them proves the key belongs to the
    same TD account that runs this workflow.
    """
    if http is None:
        import requests as http
    if configured and configured.lower() != "auto":
        url = configured.rstrip("/")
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
        except Exception as exc:  # a network error in one region must not stop the probing
            notes.append(f"{url}: {type(exc).__name__}")
            continue
        if response.status_code == 200:
            names = {t.get("name") for t in response.json().get("tables", [])}
            missing = [t for t in expect_tables if t not in names]
            if missing:
                raise RuntimeError(
                    f"TD API key works on {url} and database '{database}' exists, but tables "
                    f"{missing} created by td_ddl> are not visible. The secret td.apikey probably "
                    "belongs to a different TD account than the one running this workflow.")
            log(f"TD_ENDPOINT {url} (database '{database}' found)")
            return url
        notes.append(f"{url}: HTTP {response.status_code}")
    raise RuntimeError(
        f"No TD region accepted the API key for database '{database}' ({'; '.join(notes)}). "
        "401 = key invalid for that region, 404 = database does not exist in that account. "
        "Check secret td.apikey (a key of THIS account) and td.database.")


# --------------------------------------------------------------------- API client
class ApiHttpError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def retry_wait(retry_after, attempt):
    try:
        return min(max(float(retry_after), 0.0), 60.0) if retry_after else 2.0 ** attempt
    except ValueError:
        return 2.0 ** attempt


class ApiClient:
    """GET-only JSON client with auth, retries, and a same-host guard for next-page links."""

    def __init__(self, api, secret, session=None, sleep=time.sleep):
        self.base_url = validate_api(api)
        self.auth = api.get("auth") or {}
        self.timeout = (10, int(api.get("timeout_seconds") or 60))
        self.headers = {"Accept": "application/json", **(api.get("headers") or {})}
        self.params = {}
        self.sleep = sleep
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self._apply_auth(secret)

    def _apply_auth(self, secret):
        kind = self.auth.get("type", "none")
        if kind == "none":
            return
        if not secret:
            raise RuntimeError(f"api_secret is empty. Register the Secret api_secret "
                               f"(api.auth.type is {kind}).")
        if kind == "bearer":
            self.headers["Authorization"] = f"Bearer {secret}"
        elif kind == "header":
            self.headers[self.auth["header_name"]] = secret
        elif kind == "query":
            self.params[self.auth["query_param"]] = secret
        elif kind == "basic":
            self.session.auth = (str(self.auth.get("username") or ""), secret)

    def _url(self, path_or_url):
        if path_or_url.startswith("https://"):
            # A next-page link must stay on the configured host, so the secret is never sent elsewhere.
            if urlparse(path_or_url).netloc != urlparse(self.base_url).netloc:
                raise RuntimeError("Refusing to follow a next-page link to another host")
            return path_or_url
        return f"{self.base_url}/{path_or_url.lstrip('/')}"

    def get(self, path_or_url, params=None):
        url = self._url(path_or_url)
        label = urlparse(url).path or "/"  # path only: no query string, so no secret in logs
        query = {**self.params, **(params or {})}
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.get(url, params=query, headers=self.headers,
                                            timeout=self.timeout, allow_redirects=False)
            except Exception as exc:
                if attempt >= MAX_ATTEMPTS:
                    raise RuntimeError(f"API {label}: request failed ({type(exc).__name__})") from None
                self.sleep(min(2 ** attempt, 60))
                continue
            status = response.status_code
            if status in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                wait = retry_wait(response.headers.get("Retry-After"), attempt)
                log(f"API_RETRY {label} HTTP {status} wait={wait:.0f}s ({attempt}/{MAX_ATTEMPTS - 1})")
                self.sleep(wait)
                continue
            if not 200 <= status < 300:
                raise ApiHttpError(f"API {label}: HTTP {status}", status)
            return response


# -------------------------------------------------------------------- pagination
def get_path(obj, dotted):
    if not dotted:
        return obj
    current = obj
    for part in str(dotted).split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def extract_records(payload, records_path, label):
    value = get_path(payload, records_path)
    if not isinstance(value, list):
        where = f"records_path '{records_path}'" if records_path else "the top level of the response"
        raise RuntimeError(f"API {label}: {where} is not a list. "
                           "Check records_path in config/params.yml")
    return [item if isinstance(item, dict) else {"value": item} for item in value]


def parse_next_link(header):
    """RFC 8288 Link header -> URL of rel="next", or None."""
    for part in str(header or "").split(","):
        match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            return match.group(1)
    return None


def iter_pages(client, target, max_pages=MAX_PAGES):
    """Yield lists of records page by page, following target['pagination']."""
    pagination = target.get("pagination") or {}
    kind = pagination.get("type", "none")
    path = target["path"]
    records_path = target.get("records_path") or ""
    base = dict(target.get("params") or {})

    def read(params, url=path):
        return client.get(url, params).json()

    def records_of(payload):
        return extract_records(payload, records_path, path)

    def too_many():
        return RuntimeError(f"API {path}: more than {max_pages} pages. "
                            "Check pagination settings in config/params.yml")

    if kind == "none":
        yield records_of(read(base))
        return

    if kind == "page":
        page_param, size_param = pagination["page_param"], pagination.get("size_param")
        size = int(pagination.get("size", 100))
        page = int(pagination.get("start", 1))
        for _ in range(max_pages):
            params = {**base, page_param: page}
            if size_param:
                params[size_param] = size
            records = records_of(read(params))
            if not records:
                return
            yield records
            if size_param and len(records) < size:
                return
            page += 1
        raise too_many()

    if kind == "offset":
        offset_param, limit_param = pagination["offset_param"], pagination.get("limit_param")
        size = int(pagination.get("size", 100))
        offset = int(pagination.get("start", 0))
        for _ in range(max_pages):
            params = {**base, offset_param: offset}
            if limit_param:
                params[limit_param] = size
            records = records_of(read(params))
            if not records:
                return
            yield records
            if limit_param and len(records) < size:
                return
            offset += len(records)
        raise too_many()

    if kind == "cursor":
        cursor_param, next_path = pagination["cursor_param"], pagination["next_cursor_path"]
        cursor, seen = None, set()
        for _ in range(max_pages):
            params = dict(base)
            if cursor is not None:
                params[cursor_param] = cursor
            payload = read(params)
            records = records_of(payload)
            if records:
                yield records
            cursor = get_path(payload, next_path)
            if not cursor:
                return
            if str(cursor) in seen:
                raise RuntimeError(f"API {path}: cursor repeated; stopping to avoid a loop")
            seen.add(str(cursor))
        raise too_many()

    if kind == "link_header":
        url, params = path, base
        for _ in range(max_pages):
            response = client.get(url, params)
            records = records_of(response.json())
            if records:
                yield records
            url, params = parse_next_link(response.headers.get("Link")), None
            if not url:
                return
        raise too_many()


# ------------------------------------------------------------------ row building
def column_name(key):
    raw = str(key)
    text = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")[:MAX_COLUMN_LENGTH].strip("_")
    if not raw.isascii() or not text:
        # Non-ASCII keys (e.g. Japanese labels) get a stable hash suffix so they never collide.
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        text = f"{text}_{digest}" if text else f"c_{digest}"
    if text[0].isdigit():
        text = f"c_{text}"
    if text in RESERVED_COLUMNS:
        text = f"src_{text}"
    return text


def flatten(record, prefix="", depth=0, out=None):
    out = {} if out is None else out
    for key, value in record.items():
        name = f"{prefix}_{key}" if prefix else str(key)
        if isinstance(value, dict) and value and depth < MAX_FLATTEN_DEPTH:
            flatten(value, name, depth + 1, out)
        else:
            out[name] = value
    return out


def to_text(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def build_row(record, column_map=None):
    column_map = column_map or {}
    row = {}
    for key, value in flatten(record).items():
        name = column_name(column_map.get(key, key))
        unique, number = name, 2
        while unique in row:
            unique = f"{name}_{number}"
            number += 1
        row[unique] = to_text(value)
    row["raw_json"] = json.dumps(record, ensure_ascii=False, default=str)
    return row


def build_frame(rows, run_id, batch, imported_at, target_name):
    import pandas as pd
    columns = {}
    for row in rows:
        for key in row:
            columns.setdefault(key, None)
    meta = {
        "import_run_id": run_id,
        "import_batch": str(batch),
        "extracted_at": datetime.fromtimestamp(imported_at, timezone.utc).isoformat(),
        "target_name": target_name,
    }
    data = {"time": pd.Series([imported_at] * len(rows), dtype="int64")}
    for name in META_COLUMNS:
        data[name] = pd.Series([meta[name]] * len(rows), dtype=object)
    for key in columns:
        data[key] = pd.Series([row.get(key) for row in rows], dtype=object)
    return pd.DataFrame(data)


# ------------------------------------------------------------------------ writers
class DryRunStore:
    """write_enabled: false. Nothing is sent to Treasure Data; frames are still built and counted."""

    def load(self, table, frame, if_exists, batch):
        log(f"DRY_RUN {table} rows={len(frame)} mode={if_exists} batch={batch} (not written)")
        return len(frame)

    def swap(self, table, staging):
        log(f"DRY_RUN swap {table} <-> {staging} (not executed)")

    def close(self):
        pass


class TdStore:
    def __init__(self, api_key, endpoint, database, run_id, client=None):
        if client is None:
            import pytd
            client = pytd.Client(apikey=api_key, endpoint=endpoint, database=database)
        self.client, self.database, self.run_id = client, database, run_id

    def load(self, table, frame, if_exists, batch):
        log(f"TD_WRITE_START {self.database}.{table} rows={len(frame)} batch={batch} mode={if_exists}")
        self.client.load_table_from_dataframe(frame, f"{self.database}.{table}",
                                              writer="bulk_import", if_exists=if_exists,
                                              fmt="msgpack")
        loaded = self._count(table, batch)
        if loaded != len(frame):
            raise RuntimeError(
                f"TD verification mismatch {self.database}.{table}: expected={len(frame)} "
                f"actual={loaded} run_id={self.run_id} batch={batch}. Rows may have been rejected.")
        log(f"TD_WRITE_OK {self.database}.{table} rows={loaded} batch={batch}")
        return loaded

    def _count(self, table, batch):
        sql = (f'SELECT COUNT(1) FROM "{self.database}"."{table}" '
               f"WHERE import_run_id = '{self.run_id}' AND import_batch = '{batch}'")
        for attempt in range(3):
            loaded = int(self.client.query(sql, engine="presto")["data"][0][0])
            if loaded or attempt == 2:
                return loaded
            time.sleep(10)
        return 0

    def swap(self, table, staging):
        self.client.api_client.swap_table(self.database, table, staging)
        log(f"TD_SWAP {table} <-> {staging} (previous snapshot kept in {staging})")

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass


class TargetSink:
    """Writes the batches of one target.

    replace: batch 1 overwrites <table>_tmp, later batches append to it, and commit() swaps it
             into <table>. If anything fails before commit, <table> keeps the previous snapshot.
    append:  every batch is appended to <table>.
    """

    def __init__(self, store, table, mode, target_name, run_id):
        self.store, self.table, self.mode = store, table, mode
        self.staging = f"{table}_tmp" if mode == "replace" else table
        self.target_name, self.run_id = target_name, run_id
        self.imported_at = int(time.time())
        self.batch = 0
        self.total = 0

    def write(self, rows):
        if not rows:
            return
        self.batch += 1
        frame = build_frame(rows, self.run_id, self.batch, self.imported_at, self.target_name)
        if_exists = "overwrite" if self.mode == "replace" and self.batch == 1 else "append"
        self.total += self.store.load(self.staging, frame, if_exists, self.batch)

    def commit(self):
        if self.total == 0:
            log(f"IMPORT_EMPTY target={self.target_name} no rows; table {self.table} not changed")
            return 0
        if self.mode == "replace":
            self.store.swap(self.table, self.staging)
        return self.total


# ------------------------------------------------------------------------- import
def run_target(target_name, target, client, store, flush_records, run_id):
    validate_target(target_name, target)
    table = target_table(target_name, target)
    mode = target.get("write_mode", "replace")
    column_map = target.get("column_map") or {}
    log(f"IMPORT_START target={target_name} table={table} mode={mode}")
    sink = TargetSink(store, table, mode, target_name, run_id)
    fetched, buffer = 0, []
    for records in iter_pages(client, target):
        fetched += len(records)
        buffer.extend(build_row(record, column_map) for record in records)
        while len(buffer) >= flush_records:
            sink.write(buffer[:flush_records])
            buffer = buffer[flush_records:]
    sink.write(buffer)
    written = sink.commit()
    log(f"IMPORT_DONE target={target_name} fetched={fetched} written={written} mode={mode}")
    return fetched, written


def preflight(targets=None, api=None, **_ignored):
    cfg = settings()
    if not isinstance(targets, dict) or not targets:
        raise RuntimeError("targets must be a non-empty map in config/params.yml")
    for name, target in targets.items():
        if not isinstance(target, dict) or not isinstance(target.get("enabled"), bool):
            raise RuntimeError(f"targets.{name}.enabled must be true or false")
    enabled = {name: t for name, t in targets.items() if t["enabled"]}
    if not enabled:
        raise RuntimeError("No target has enabled: true in config/params.yml")
    if cfg["write_enabled"]:
        expected = []
        for name, target in enabled.items():
            validate_target(name, target)
            expected.append(target_table(name, target))
        resolve_td_endpoint(cfg["td_api_key"], cfg["database"], cfg["td_api_server"],
                            expect_tables=expected)
    else:
        log("TD_CHECK_SKIPPED write_enabled=false")
    client = ApiClient(api, api_secret())
    for name, target in enabled.items():
        validate_target(name, target)
        records = next(iter_pages(client, target), [])
        columns = list(build_row(records[0]).keys())[:40] if records else []
        log(f"PREFLIGHT_TARGET {name} first_page_records={len(records)} columns={columns}")
    log(f"PREFLIGHT_OK targets={len(enabled)} write_enabled={cfg['write_enabled']}")


def import_target(target_name=None, target=None, api=None, **_ignored):
    cfg = settings()
    if not target_name or not isinstance(target, dict):
        raise RuntimeError("import_target needs target_name and target (see td_gam_api_import.dig)")
    validate_target(target_name, target)
    table = target_table(target_name, target)
    run_id = uuid4().hex
    client = ApiClient(api, api_secret())
    if cfg["write_enabled"]:
        endpoint = resolve_td_endpoint(cfg["td_api_key"], cfg["database"], cfg["td_api_server"],
                                       expect_tables=[table])
        store = TdStore(cfg["td_api_key"], endpoint, cfg["database"], run_id)
    else:
        store = DryRunStore()
    try:
        return run_target(target_name, target, client, store, cfg["flush_records"], run_id)
    except Exception as exc:
        log(f"IMPORT_FAILED target={target_name} {redact(exc)}")
        raise
    finally:
        store.close()
