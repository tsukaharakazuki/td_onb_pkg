"""Google Ad Manager (REST v1) -> Treasure Data importer (gam2td).

Called from td_gam_api_import.dig through py>:
- preflight(gam, targets): TD region/table check, OAuth refresh, network time zone,
  sample reads of line items and orders, and a one-day report check.
- import_resource(resource, gam): resource = line_items | orders | line_item_daily.

Design
- line_items / orders: full snapshot (replace) of all line items / orders.
- line_item_daily: one persistent, hidden Ad Manager report per (target, relative range).
  The v1 API has no report delete, so the report is found by displayName and reused on every
  run; it is created only once. Rows are written as a full snapshot (replace) of the range.
- Typed columns per table (INT / FLOAT / TEXT). Each table is rebuilt on every run, so the
  column types stay stable.
- Only counts, column names and HTTP statuses are logged. No business values are logged.

Only libraries preinstalled in treasuredata/customscript-python:3.12.11-td4 are used
(requests, pandas, pytd). zoneinfo is in the standard library.
"""
import json
import os
import re
import time
from datetime import date, datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

GAM_BASE = "https://admanager.googleapis.com/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TD_ENDPOINTS = (
    "https://api.treasuredata.com",       # US
    "https://api.treasuredata.co.jp",     # Tokyo
    "https://api.eu01.treasuredata.com",  # EU
    "https://api.ap02.treasuredata.com",  # Korea
)
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 4
PAGE_SIZE = 1000
REPORT_TIMEOUT_SEC = 3600
RESOURCES = ("line_items", "orders", "line_item_daily")
TABLES = {"line_items": "gam_line_items", "orders": "gam_orders", "line_item_daily": "gam_line_item_daily"}
# Relative date ranges that are used for the persistent daily report (Ad Manager RelativeDateRange).
RELATIVE_RANGES = (
    "YESTERDAY", "LAST_7_DAYS", "LAST_30_DAYS", "LAST_60_DAYS", "LAST_90_DAYS", "LAST_180_DAYS",
    "LAST_365_DAYS", "LAST_3_MONTHS", "LAST_6_MONTHS", "LAST_12_MONTHS", "ALL_AVAILABLE",
    "LAST_MONTH", "LAST_YEAR", "THIS_MONTH", "THIS_YEAR",
)
# Position of each name matters: fetchRows returns values in the same order as the definition.
DAILY_DIMENSIONS = ("DATE", "ORDER_ID", "ORDER_NAME", "LINE_ITEM_ID", "LINE_ITEM_NAME")
DAILY_METRICS = (
    "AD_SERVER_IMPRESSIONS",
    "AD_SERVER_CLICKS",
    "AD_SERVER_ACTIVE_VIEW_VIEWABLE_IMPRESSIONS",
    "AD_SERVER_ACTIVE_VIEW_MEASURABLE_IMPRESSIONS",
)
# Column -> "int" | "float" | "str". Columns are written in this order.
SCHEMAS = {
    "line_items": {
        "line_item_id": "int", "line_item_name": "str", "order_id": "int", "order_name": "str",
        "status": "str", "line_item_type": "str", "cost_type": "str", "rate_currency_code": "str",
        "rate_amount": "float", "goal_type": "str", "goal_unit_type": "str", "goal_units": "int",
        "start_time": "str", "end_time": "str", "target_end_time": "str", "priority": "int",
        "archived": "int", "notes": "str", "raw_json": "str",
    },
    "orders": {
        "order_id": "int", "order_name": "str", "status": "str", "advertiser": "str",
        "agency": "str", "currency_code": "str", "start_time": "str", "end_time": "str",
        "archived": "int", "impressions_delivered": "int", "total_clicks_delivered": "int",
        "total_viewable_impressions_delivered": "int", "raw_json": "str",
    },
    "line_item_daily": {
        "report_date": "str", "order_id": "int", "order_name": "str", "line_item_id": "int",
        "line_item_name": "str", "impressions": "int", "clicks": "int", "ctr": "float",
        "viewable_impressions": "int", "measurable_impressions": "int", "viewable_rate": "float",
    },
}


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


SECRET_ENV_NAMES = ("GAM_CLIENT_SECRET", "GAM_REFRESH_TOKEN", "TD_API_KEY")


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


# ------------------------------------------------------------------ configuration
def validate_gam(gam):
    if not isinstance(gam, dict):
        raise RuntimeError("gam must be a map in config/params.yml")
    network_code = str(gam.get("network_code") or "").strip()
    if not re.fullmatch(r"\d{4,20}", network_code):
        raise RuntimeError("gam.network_code must be the numeric Ad Manager network code "
                           "(set it in config/params.yml)")
    project_id = str(gam.get("gcp_project_id") or "").strip()
    if project_id == "your-gcp-project-id" or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project_id):
        raise RuntimeError("gam.gcp_project_id must be the Google Cloud project ID where the "
                           "Ad Manager API is enabled (sent as x-goog-user-project)")
    daily = gam.get("daily") or {}
    relative = str(daily.get("relative_range") or "LAST_365_DAYS")
    if relative not in RELATIVE_RANGES:
        raise RuntimeError(f"gam.daily.relative_range must be one of {RELATIVE_RANGES}")
    return {
        "network_code": network_code,
        "project_id": project_id,
        "report_timezone": str(gam.get("report_timezone") or "").strip(),
        "relative_range": relative,
        "include_archived_line_items": bool(gam.get("include_archived_line_items", True)),
    }


def gam_credentials():
    return {
        "client_id": env("GAM_CLIENT_ID", required=True),
        "client_secret": env("GAM_CLIENT_SECRET", required=True),
        "refresh_token": env("GAM_REFRESH_TOKEN", required=True),
    }


# ------------------------------------------------------------------- GAM client
class GamApiError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def api_error_message(response):
    try:
        error = (response.json() or {}).get("error") or {}
        return redact(error.get("message") or "")
    except Exception:
        return ""


def retry_wait(retry_after, attempt):
    try:
        return min(max(float(retry_after), 0.0), 60.0) if retry_after else 2.0 ** attempt
    except ValueError:
        return 2.0 ** attempt


class GamClient:
    """REST v1 client: OAuth refresh-token auth, retries, one token refresh on 401."""

    def __init__(self, network_code, project_id, credentials, session=None,
                 sleep=time.sleep, clock=time.time):
        self.network_code = network_code
        self.project_id = project_id
        self.credentials = credentials
        self.sleep, self.clock = sleep, clock
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self.token = None
        self.expires_at = 0.0

    def _refresh(self):
        response = self.session.post(TOKEN_URL, data={
            "grant_type": "refresh_token",
            "client_id": self.credentials["client_id"],
            "client_secret": self.credentials["client_secret"],
            "refresh_token": self.credentials["refresh_token"],
        }, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"OAuth token refresh failed: HTTP {response.status_code}. Check "
                               "gam_client_id / gam_client_secret / gam_refresh_token "
                               "(re-issue the refresh token if it was revoked).")
        payload = response.json() or {}
        if not payload.get("access_token"):
            raise RuntimeError("OAuth response has no access_token")
        self.token = payload["access_token"]
        self.expires_at = self.clock() + int(payload.get("expires_in", 3600))

    def _ensure_token(self):
        if not self.token or self.clock() > self.expires_at - 60:
            self._refresh()

    def request(self, method, path, params=None, body=None):
        label = path.split("?")[0]
        url = f"{GAM_BASE}/{path.lstrip('/')}"
        attempt, refreshed = 0, False
        while True:
            attempt += 1
            self._ensure_token()
            headers = {
                "Authorization": f"Bearer {self.token}",
                "x-goog-user-project": self.project_id,
                "Accept": "application/json",
            }
            try:
                response = self.session.request(method, url, params=params, json=body,
                                                headers=headers, timeout=(10, 120),
                                                allow_redirects=False)
            except Exception as exc:  # never include the URL or headers in the message
                if attempt >= MAX_ATTEMPTS:
                    raise RuntimeError(f"GAM {method} {label}: request failed "
                                       f"({type(exc).__name__})") from None
                self.sleep(min(2 ** attempt, 60))
                continue
            status = response.status_code
            if status == 401 and not refreshed:
                log("GAM_TOKEN_REFRESH access token rejected; refreshing once")
                self._refresh()
                refreshed = True
                continue
            if status in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                wait = retry_wait(response.headers.get("Retry-After"), attempt)
                log(f"GAM_RETRY {method} {label} HTTP {status} wait={wait:.0f}s "
                    f"({attempt}/{MAX_ATTEMPTS - 1})")
                self.sleep(wait)
                continue
            if not 200 <= status < 300:
                detail = api_error_message(response)
                raise GamApiError(f"GAM {method} {label}: HTTP {status} {detail}".rstrip(), status)
            return response.json() if response.content else {}


def list_all(client, path, key, params=None):
    items, token = [], None
    while True:
        query = {"pageSize": PAGE_SIZE, **(params or {})}
        if token:
            query["pageToken"] = token
        payload = client.request("GET", path, params=query)
        items.extend(payload.get(key) or [])
        token = payload.get("nextPageToken")
        if not token:
            return items


def network_info(client):
    return client.request("GET", f"networks/{client.network_code}")


def resolve_timezone(configured, network):
    network_tz = network.get("timeZone")
    if not network_tz:
        raise RuntimeError("networks.get returned no timeZone")
    if configured and configured != network_tz:
        raise RuntimeError(f"gam.report_timezone ({configured}) differs from the network time zone "
                           f"({network_tz}). Leave report_timezone empty to use the network time zone.")
    tz_name = configured or network_tz
    try:
        ZoneInfo(tz_name)
    except Exception:
        raise RuntimeError(f"Unknown time zone '{tz_name}'. Set gam.report_timezone to an IANA name "
                           "such as Asia/Tokyo.") from None
    return tz_name


# ---------------------------------------------------------------- reports (v1)
def find_or_create_report(client, display_name, relative_range, dimensions, metrics):
    """Return the resource name of the persistent report with this displayName."""
    for report in list_all(client, f"networks/{client.network_code}/reports", "reports"):
        if report.get("displayName") == display_name:
            log(f"REPORT_REUSED {display_name}")
            return report["name"]
    body = {"report": {
        "displayName": display_name,
        "reportDefinition": {
            "dimensions": list(dimensions),
            "metrics": list(metrics),
            "dateRange": {"relative": relative_range},
            "reportType": "HISTORICAL",
        },
    }}
    created = client.request("POST", f"networks/{client.network_code}/reports", body=body)
    log(f"REPORT_CREATED {display_name}")
    return created["name"]


def run_report(client, report_name):
    """Start the report and poll its operation. Returns the result resource name."""
    operation = client.request("POST", f"{report_name}:run", body={})
    operation_name = operation.get("name")
    if not operation_name:
        raise RuntimeError("reports.run returned no operation name")
    deadline = client.clock() + REPORT_TIMEOUT_SEC
    wait = 5
    while True:
        state = client.request("GET", operation_name)
        if state.get("done"):
            if state.get("error"):
                message = redact((state["error"] or {}).get("message") or "")
                raise RuntimeError(f"GAM report run failed: {message}")
            result = (state.get("response") or {}).get("reportResult")
            if not result:
                raise RuntimeError("GAM report finished without reportResult")
            return result
        if client.clock() > deadline:
            raise RuntimeError(f"GAM report did not finish within {REPORT_TIMEOUT_SEC} seconds")
        client.sleep(wait)
        wait = min(wait * 2, 60)


def iter_report_rows(client, result_name):
    token = None
    while True:
        params = {"pageSize": PAGE_SIZE}
        if token:
            params["pageToken"] = token
        payload = client.request("GET", f"{result_name}:fetchRows", params=params)
        for row in payload.get("rows") or []:
            yield row
        token = payload.get("nextPageToken")
        if not token:
            return


def read_value(value):
    """ReportValue is a oneof. int64 values arrive as JSON strings."""
    if not isinstance(value, dict):
        return value
    if "intValue" in value:
        return to_int(value["intValue"])
    if "doubleValue" in value:
        return to_float(value["doubleValue"])
    if "stringValue" in value:
        return value["stringValue"]
    if "boolValue" in value:
        return value["boolValue"]
    return None


def parse_report_date(value):
    """DATE dimension -> date. Accepts 'YYYY-MM-DD', {year, month, day} or YYYYMMDD."""
    if isinstance(value, dict) and {"year", "month", "day"} <= set(value):
        return date(int(value["year"]), int(value["month"]), int(value["day"]))
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    text = str(value) if isinstance(value, int) else (value if isinstance(value, str) else "")
    if re.fullmatch(r"\d{8}", text):
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    raise RuntimeError(f"Unrecognized DATE value type {type(value).__name__}; "
                       "check the format returned by fetchRows")


def daily_record(row, tz_name):
    """One fetchRows row -> (time_epoch, record) for gam_line_item_daily."""
    dims = [read_value(v) for v in row.get("dimensionValues") or []]
    groups = row.get("metricValueGroups") or []
    if len(dims) != len(DAILY_DIMENSIONS) or not groups:
        raise RuntimeError("GAM report row does not match the report definition "
                           f"(dimensions={len(dims)}, expected {len(DAILY_DIMENSIONS)})")
    mets = [read_value(v) for v in groups[0].get("primaryValues") or []]
    if len(mets) != len(DAILY_METRICS):
        raise RuntimeError(f"GAM report row has {len(mets)} metrics, expected {len(DAILY_METRICS)}")
    day = parse_report_date(dims[0])
    impressions, clicks = to_int(mets[0]), to_int(mets[1])
    viewable, measurable = to_int(mets[2]), to_int(mets[3])
    record = {
        "report_date": day.isoformat(),
        "order_id": to_int(dims[1]),
        "order_name": to_text(dims[2]),
        "line_item_id": to_int(dims[3]),
        "line_item_name": to_text(dims[4]),
        "impressions": impressions,
        "clicks": clicks,
        "ctr": (clicks / impressions) if impressions else None,
        "viewable_impressions": viewable,
        "measurable_impressions": measurable,
        "viewable_rate": (viewable / measurable) if measurable else None,
    }
    epoch = int(datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(tz_name)).timestamp())
    return epoch, record


# ------------------------------------------------------------------ resources
def resource_id(name):
    """'networks/1/lineItems/2' -> 2."""
    if not name:
        return None
    return to_int(str(name).rsplit("/", 1)[-1])


def money_amount(money):
    """Google Money {units, nanos} -> float amount."""
    if not isinstance(money, dict):
        return None
    units = to_int(money.get("units")) or 0
    nanos = to_int(money.get("nanos")) or 0
    return units + nanos / 1e9


def line_item_row(item):
    goal = item.get("goal") or {}
    rate = item.get("rate") or {}
    return {
        "line_item_id": resource_id(item.get("name")),
        "line_item_name": item.get("displayName"),
        "order_id": resource_id(item.get("order")),
        "order_name": item.get("orderDisplayName"),
        "status": item.get("status"),
        "line_item_type": item.get("lineItemType"),
        "cost_type": item.get("costType"),
        "rate_currency_code": rate.get("currencyCode"),
        "rate_amount": money_amount(rate),
        "goal_type": goal.get("goalType"),
        "goal_unit_type": goal.get("unitType"),
        "goal_units": goal.get("units"),
        "start_time": item.get("startTime"),
        "end_time": item.get("endTime"),
        "target_end_time": item.get("targetEndTime"),
        "priority": item.get("priority"),
        "archived": item.get("archived"),
        "notes": item.get("notes"),
        "raw_json": json.dumps(item, ensure_ascii=False, default=str),
    }


def order_row(order):
    return {
        "order_id": resource_id(order.get("name")),
        "order_name": order.get("displayName"),
        "status": order.get("status"),
        "advertiser": order.get("advertiser"),
        "agency": order.get("agency"),
        "currency_code": order.get("currencyCode"),
        "start_time": order.get("startTime"),
        "end_time": order.get("endTime"),
        "archived": order.get("archived"),
        "impressions_delivered": order.get("impressionsDelivered"),
        "total_clicks_delivered": order.get("totalClicksDelivered"),
        "total_viewable_impressions_delivered": order.get("totalViewableImpressionsDelivered"),
        "raw_json": json.dumps(order, ensure_ascii=False, default=str),
    }


# ------------------------------------------------------------------ typed values
def to_int(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,19}\s*", value):
        return int(value)
    return None


def to_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def build_frame(rows, schema, times, run_id, batch, extracted_at):
    import pandas as pd
    count = len(rows)
    data = {"time": pd.Series(times, dtype="int64")}
    for name, kind in schema.items():
        values = [row.get(name) for row in rows]
        if kind == "int":
            data[name] = pd.Series([to_int(v) for v in values], dtype="Int64")
        elif kind == "float":
            data[name] = pd.Series([to_float(v) for v in values], dtype=object)
        else:
            data[name] = pd.Series([to_text(v) for v in values], dtype=object)
    data["import_run_id"] = pd.Series([run_id] * count, dtype=object)
    data["import_batch"] = pd.Series([str(batch)] * count, dtype=object)
    data["extracted_at"] = pd.Series([extracted_at] * count, dtype=object)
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
            raise RuntimeError(f"TD verification mismatch {self.database}.{table}: expected={len(frame)} "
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


class SnapshotSink:
    """Replace-only writer. Batches go to <table>_tmp; commit() swaps them into <table>.
    If anything fails before commit, <table> keeps its previous snapshot."""

    def __init__(self, store, table, schema, run_id, flush_records):
        self.store, self.table, self.schema = store, table, schema
        self.staging = f"{table}_tmp"
        self.run_id, self.flush_records = run_id, flush_records
        self.extracted_at = datetime.now(timezone.utc).isoformat()
        self.rows, self.times = [], []
        self.batch, self.total = 0, 0

    def add(self, row, time_value):
        self.rows.append(row)
        self.times.append(time_value)
        if len(self.rows) >= self.flush_records:
            self._flush()

    def _flush(self):
        if not self.rows:
            return
        self.batch += 1
        frame = build_frame(self.rows, self.schema, self.times, self.run_id, self.batch, self.extracted_at)
        if_exists = "overwrite" if self.batch == 1 else "append"
        self.total += self.store.load(self.staging, frame, if_exists, self.batch)
        self.rows, self.times = [], []

    def commit(self):
        self._flush()
        if self.total == 0:
            log(f"IMPORT_EMPTY no rows; table {self.table} not changed")
            return 0
        self.store.swap(self.table, self.staging)
        return self.total


# ------------------------------------------------------------------------ import
def import_line_items(client, gam_cfg, sink, now_epoch):
    params = {}
    if not gam_cfg["include_archived_line_items"]:
        params["filter"] = "archived = false"
    items = list_all(client, f"networks/{client.network_code}/lineItems", "lineItems", params)
    for item in items:
        sink.add(line_item_row(item), now_epoch)
    return len(items)


def import_orders(client, gam_cfg, sink, now_epoch):
    orders = list_all(client, f"networks/{client.network_code}/orders", "orders")
    for order in orders:
        sink.add(order_row(order), now_epoch)
    return len(orders)


def daily_display_name(relative_range):
    return f"td_gam_api_import:line_item_daily:{relative_range}"


def import_line_item_daily(client, gam_cfg, sink, tz_name):
    report_name = find_or_create_report(client, daily_display_name(gam_cfg["relative_range"]),
                                        gam_cfg["relative_range"], DAILY_DIMENSIONS, DAILY_METRICS)
    result = run_report(client, report_name)
    fetched = 0
    for row in iter_report_rows(client, result):
        epoch, record = daily_record(row, tz_name)
        sink.add(record, epoch)
        fetched += 1
    return fetched


def gam_client(gam_cfg):
    return GamClient(gam_cfg["network_code"], gam_cfg["project_id"], gam_credentials())


def resolve_td_endpoint(api_key, database, configured, expect_tables=(), http=None):
    """Return the TD endpoint where this API key can see `database` and the given tables."""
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
        except Exception as exc:
            notes.append(f"{url}: {type(exc).__name__}")
            continue
        if response.status_code == 200:
            names = {t.get("name") for t in response.json().get("tables", [])}
            missing = [t for t in expect_tables if t not in names]
            if missing:
                raise RuntimeError(f"TD API key works on {url} and database '{database}' exists, but tables "
                                   f"{missing} created by td_ddl> are not visible. The secret td.apikey "
                                   "probably belongs to a different TD account than this workflow.")
            log(f"TD_ENDPOINT {url} (database '{database}' found)")
            return url
        notes.append(f"{url}: HTTP {response.status_code}")
    raise RuntimeError(f"No TD region accepted the API key for database '{database}' ({'; '.join(notes)}). "
                       "Check secret td.apikey (a key of THIS account) and td.database.")


def preflight(gam=None, targets=None, **_ignored):
    cfg = settings()
    gam_cfg = validate_gam(gam)
    targets = targets or {}
    if cfg["write_enabled"]:
        expected = [TABLES[r] for r in RESOURCES if targets.get(r)]
        resolve_td_endpoint(cfg["td_api_key"], cfg["database"], cfg["td_api_server"],
                            expect_tables=expected)
    else:
        log("TD_CHECK_SKIPPED write_enabled=false")
    client = gam_client(gam_cfg)
    network = network_info(client)
    tz_name = resolve_timezone(gam_cfg["report_timezone"], network)
    log(f"NETWORK_OK timezone={tz_name} currency={network.get('currencyCode')}")
    if targets.get("line_items"):
        sample = client.request("GET", f"networks/{client.network_code}/lineItems", params={"pageSize": 5})
        log(f"PREFLIGHT_LINE_ITEMS sample_records={len(sample.get('lineItems') or [])}")
    if targets.get("orders"):
        sample = client.request("GET", f"networks/{client.network_code}/orders", params={"pageSize": 5})
        log(f"PREFLIGHT_ORDERS sample_records={len(sample.get('orders') or [])}")
    if targets.get("line_item_daily"):
        report_name = find_or_create_report(client, "td_gam_api_import:preflight:YESTERDAY", "YESTERDAY",
                                            DAILY_DIMENSIONS, DAILY_METRICS)
        result = run_report(client, report_name)
        rows = 0
        for row in iter_report_rows(client, result):
            daily_record(row, tz_name)  # raises if the row shape or DATE format is not understood
            rows += 1
        log(f"PREFLIGHT_REPORT yesterday_rows={rows} shape=ok")
    log("PREFLIGHT_OK")


def import_resource(resource=None, gam=None, **_ignored):
    if resource not in RESOURCES:
        raise RuntimeError(f"resource must be one of {RESOURCES}")
    cfg = settings()
    gam_cfg = validate_gam(gam)
    client = gam_client(gam_cfg)
    network = network_info(client)
    tz_name = resolve_timezone(gam_cfg["report_timezone"], network)
    table = TABLES[resource]
    run_id = uuid4().hex
    if cfg["write_enabled"]:
        endpoint = resolve_td_endpoint(cfg["td_api_key"], cfg["database"], cfg["td_api_server"],
                                       expect_tables=[table])
        store = TdStore(cfg["td_api_key"], endpoint, cfg["database"], run_id)
    else:
        store = DryRunStore()
    sink = SnapshotSink(store, table, SCHEMAS[resource], run_id, cfg["flush_records"])
    log(f"IMPORT_START resource={resource} table={table} mode=replace")
    try:
        now_epoch = int(time.time())
        if resource == "line_items":
            fetched = import_line_items(client, gam_cfg, sink, now_epoch)
        elif resource == "orders":
            fetched = import_orders(client, gam_cfg, sink, now_epoch)
        else:
            fetched = import_line_item_daily(client, gam_cfg, sink, tz_name)
        written = sink.commit()
        log(f"IMPORT_DONE resource={resource} fetched={fetched} written={written}")
        return fetched, written
    except Exception as exc:
        log(f"IMPORT_FAILED resource={resource} {redact(exc)}")
        raise
    finally:
        store.close()
