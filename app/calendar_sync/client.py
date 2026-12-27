"""Google 行事曆 API 用戶端：真的（服務帳戶）與記憶體假行事曆（測試用）兩種，介面相同。

真的用戶端建立時就綁定一個 calendarId（建立前檢查過白名單），之後每個方法都
沒有「指定行事曆」的參數，程式裡任何地方都不可能拿它去寫別本行事曆。

只用 google-auth 把服務帳戶換成 access token，REST 呼叫照 app/notifications.py 的
作法用 urllib 自己打，不引入整個 google-api-python-client。
"""
import copy
import itertools
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Iterator

from app.calendar_sync.config import SyncConfig, ensure_real_client_allowed, validate_calendar_id

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
API_BASE = "https://www.googleapis.com/calendar/v3"
TIMEOUT_SECONDS = 20
_RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}


class CalendarApiError(Exception):
    """API 呼叫失敗。status 為 None 代表網路層錯誤（連不上、逾時）。"""

    def __init__(self, status: int | None, message: str, reason: str | None = None):
        super().__init__(f"{status or '網路錯誤'}：{message}")
        self.status = status
        self.reason = reason
        self.message = message

    @property
    def retryable(self) -> bool:
        if self.status is None or self.status == 429 or self.status >= 500:
            return True
        return self.status == 403 and self.reason in _RATE_LIMIT_REASONS


class CalendarAuthError(CalendarApiError):
    """驗證或權限問題（金鑰失效、行事曆沒分享給服務帳戶…），整批同步要停下來等人處理。"""


def _raise_for_response(status: int, body: bytes) -> None:
    message, reason = "", None
    try:
        err = json.loads(body.decode("utf-8")).get("error", {})
        message = str(err.get("message", ""))[:300]
        errors = err.get("errors") or []
        if errors:
            reason = errors[0].get("reason")
    except (ValueError, AttributeError):
        message = body[:200].decode("utf-8", "replace")
    if status in (401, 403) and reason not in _RATE_LIMIT_REASONS:
        raise CalendarAuthError(status, message or "沒有權限", reason)
    raise CalendarApiError(status, message or "API 錯誤", reason)


# ---------------------------------------------------------------- 真的 Google


def _make_auth_request():
    """google-auth 換 token 時用的 HTTP 傳輸，用 urllib 實作，不另外裝 requests。"""
    from google.auth import exceptions as auth_exceptions
    from google.auth import transport

    class _Response(transport.Response):
        def __init__(self, status, headers, data):
            self._status, self._headers, self._data = status, headers, data

        @property
        def status(self):
            return self._status

        @property
        def headers(self):
            return self._headers

        @property
        def data(self):
            return self._data

    class _Request(transport.Request):
        def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
            if isinstance(body, str):
                body = body.encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout or TIMEOUT_SECONDS) as resp:
                    return _Response(resp.status, dict(resp.headers), resp.read())
            except urllib.error.HTTPError as exc:
                return _Response(exc.code, dict(exc.headers or {}), exc.read())
            except (urllib.error.URLError, OSError) as exc:
                raise auth_exceptions.TransportError(str(exc)) from exc

    return _Request()


class GoogleCalendarClient:
    def __init__(self, config: SyncConfig):
        ensure_real_client_allowed(config)
        from google.oauth2 import service_account

        self.calendar_id = validate_calendar_id(config.calendar_id)
        self._credentials = service_account.Credentials.from_service_account_file(
            str(config.key_file), scopes=SCOPES
        )
        self._auth_request = _make_auth_request()
        self._lock = threading.Lock()
        self._events_url = f"{API_BASE}/calendars/{urllib.parse.quote(self.calendar_id, safe='')}/events"

    def _token(self) -> str:
        from google.auth import exceptions as auth_exceptions

        with self._lock:
            if not self._credentials.valid:
                try:
                    self._credentials.refresh(self._auth_request)
                except auth_exceptions.RefreshError as exc:
                    raise CalendarAuthError(401, f"服務帳戶換取 token 失敗（{type(exc).__name__}）") from exc
                except auth_exceptions.TransportError as exc:
                    raise CalendarApiError(None, f"換取 token 時連不上 Google（{exc}）") from exc
            return self._credentials.token

    def _call(self, method: str, url: str, params: dict | None = None, body: dict | None = None):
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "User-Agent": "coaching-record-tool/1.0",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            _raise_for_response(exc.code, exc.read())
        except (urllib.error.URLError, OSError) as exc:
            raise CalendarApiError(None, str(exc)) from exc
        return json.loads(raw.decode("utf-8")) if raw else None

    def _event_url(self, event_id: str) -> str:
        return f"{self._events_url}/{urllib.parse.quote(event_id, safe='')}"

    def list_events(self, time_min: datetime, private_property: str | None = None) -> Iterator[dict]:
        """time_min 之後結束的事件（不含已刪除），自動翻頁。"""
        params = {
            "timeMin": time_min.isoformat(),
            "singleEvents": "true",
            "showDeleted": "false",
            "maxResults": "2500",
        }
        if private_property:
            params["privateExtendedProperty"] = private_property
        while True:
            try:
                page = self._call("GET", self._events_url, params=params)
            except CalendarApiError as exc:
                if exc.status == 404:  # 行事曆不存在或沒分享給服務帳戶
                    raise CalendarAuthError(404, "找不到行事曆（可能沒有分享給服務帳戶）") from exc
                raise
            yield from page.get("items", [])
            token = page.get("nextPageToken")
            if not token:
                return
            params["pageToken"] = token

    def get_event(self, event_id: str) -> dict:
        return self._call("GET", self._event_url(event_id))

    def insert_event(self, body: dict) -> dict:
        return self._call("POST", self._events_url, body=body)

    def patch_event(self, event_id: str, body: dict) -> dict:
        return self._call("PATCH", self._event_url(event_id), body=body)

    def delete_event(self, event_id: str) -> None:
        self._call("DELETE", self._event_url(event_id))


def build_client(config: SyncConfig) -> GoogleCalendarClient:
    return GoogleCalendarClient(config)


# ---------------------------------------------------------------- 假行事曆（測試用）


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class FakeCalendarClient:
    """記憶體裡的行事曆，模擬 Google 會遇到的行為：自訂 ID 重複回 409、刪除後
    留下 cancelled 墓碑（再刪回 410、可用 patch 救回）、私有屬性篩選、timeMin 篩選。

    fail_next[op] 放例外清單，下一次呼叫該操作時依序丟出，用來測失敗與重試。"""

    def __init__(self, calendar_id: str = "fake-calendar@group.calendar.google.com"):
        self.calendar_id = calendar_id
        self.events: dict[str, dict] = {}
        self.calls: list[tuple[str, str | None]] = []
        self.fail_next: dict[str, list[Exception]] = {}
        self._ids = itertools.count(1)

    # 測試輔助
    def add_existing(self, body: dict) -> dict:
        """直接放一筆既有事件（例如 Grok 當初建的），不算一次 API 呼叫。"""
        event = copy.deepcopy(body)
        event.setdefault("id", f"grok{next(self._ids)}")
        event.setdefault("status", "confirmed")
        self.events[event["id"]] = event
        return copy.deepcopy(event)

    def live_events(self) -> list[dict]:
        return [copy.deepcopy(e) for e in self.events.values() if e.get("status") != "cancelled"]

    def write_calls(self) -> list[tuple[str, str | None]]:
        return [c for c in self.calls if c[0] in ("insert", "patch", "delete")]

    def _maybe_fail(self, op: str) -> None:
        queue = self.fail_next.get(op)
        if queue:
            raise queue.pop(0)

    # 介面
    def list_events(self, time_min: datetime, private_property: str | None = None) -> Iterator[dict]:
        self.calls.append(("list", None))
        self._maybe_fail("list")
        key, _, value = (private_property or "").partition("=")
        result = []
        for event in self.events.values():
            if event.get("status") == "cancelled":
                continue
            end = event.get("end", {}).get("dateTime")
            if end and _parse_dt(end) <= time_min:
                continue
            if private_property:
                private = event.get("extendedProperties", {}).get("private", {})
                if private.get(key) != value:
                    continue
            result.append(copy.deepcopy(event))
        return iter(result)

    def get_event(self, event_id: str) -> dict:
        self.calls.append(("get", event_id))
        self._maybe_fail("get")
        if event_id not in self.events:
            raise CalendarApiError(404, "Not Found")
        return copy.deepcopy(self.events[event_id])

    def insert_event(self, body: dict) -> dict:
        event_id = body.get("id") or f"auto{next(self._ids)}"
        self.calls.append(("insert", event_id))
        self._maybe_fail("insert")
        if event_id in self.events:
            raise CalendarApiError(409, "The requested identifier already exists.", "duplicate")
        event = copy.deepcopy(body)
        event["id"] = event_id
        event.setdefault("status", "confirmed")
        self.events[event_id] = event
        return copy.deepcopy(event)

    def patch_event(self, event_id: str, body: dict) -> dict:
        self.calls.append(("patch", event_id))
        self._maybe_fail("patch")
        if event_id not in self.events:
            raise CalendarApiError(404, "Not Found")
        event = self.events[event_id]
        for k, v in copy.deepcopy(body).items():
            if k == "extendedProperties":
                ext = event.setdefault("extendedProperties", {})
                for scope, props in v.items():
                    ext.setdefault(scope, {}).update(props)
            else:
                event[k] = v
        return copy.deepcopy(event)

    def delete_event(self, event_id: str) -> None:
        self.calls.append(("delete", event_id))
        self._maybe_fail("delete")
        if event_id not in self.events:
            raise CalendarApiError(404, "Not Found")
        if self.events[event_id].get("status") == "cancelled":
            raise CalendarApiError(410, "Resource has been deleted", "deleted")
        self.events[event_id]["status"] = "cancelled"
