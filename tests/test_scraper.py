import json
from datetime import datetime
from email.utils import format_datetime

import pytest

from parser import TZ_CN, ListItem
from scraper import resolve_config, resolve_window_days, run_once, select_candidates
from test_github_state import FakeGh


class FakeResponse:
    def __init__(self, status_code, text, date_ts):
        self.status_code = status_code
        self.text = text
        self.headers = {"Date": format_datetime(datetime.fromtimestamp(date_ts, TZ_CN))}


class FakeHttpClient:
    def __init__(self, now_ts):
        self.now_ts = now_ts
        self.requests = []
        self.index_responses = []
        self.ajax_pages = {}

    def request(self, method, url, data=None, **kwargs):
        self.requests.append((method, url, dict(data or {})))
        if url.startswith("https://pc.514200.com/index.php"):
            if self.index_responses:
                item = self.index_responses.pop(0)
            else:
                item = self.ajax_pages.get("index", "<ul id='ShowPCList'></ul>")
            if isinstance(item, Exception):
                raise item
            if isinstance(item, str):
                return FakeResponse(200, item, self.now_ts)
            return item

        if "Ajax_Info.php" in url:
            page = str((data or {}).get("page", ""))
            body = self.ajax_pages.get(page, "nodata")
            return FakeResponse(200, body, self.now_ts)

        raise AssertionError("unexpected HTTP endpoint (should be list only): " + url)


def dt_str(ts, fmt="%Y-%m-%d %H:%M"):
    return datetime.fromtimestamp(ts, TZ_CN).strftime(fmt)


def item_html(pc_id, phone, dep_ts):
    dep_text = dt_str(dep_ts) + "出发"
    tel = "tel:{}".format(phone) if phone else "javascript:viod();"
    return (
        '<a href="PinCheInfo.php?PCID={0}"><li>'
        '<div class="way"><span class="FindCar">车找人</span> 广州 → 大埔</div>'
        '<div class="time">{1}</div>'
        '<a class="tel" href="{2}" id="ViewContact{0}">拨号</a>'
        '</li></a>'
    ).format(pc_id, dep_text, tel)


def test_resolve_config_defaults_and_overrides():
    assert resolve_config({}) == (False, 1)
    assert resolve_config({"FORCE": "TRUE", "THRESHOLD_OVERRIDE": " 5 "}) == (True, 5)


def test_resolve_window_days_configurable():
    assert resolve_window_days({}) == 2
    assert resolve_window_days({"DEPARTURE_WINDOW_DAYS": "1"}) == 1
    assert resolve_window_days({"DEPARTURE_WINDOW_DAYS": "3"}) == 3
    assert resolve_window_days({"DEPARTURE_WINDOW_DAYS": "2", "WINDOW_DAYS_OVERRIDE": " 5 "}) == 5


@pytest.mark.parametrize("bad_env", [
    {"THRESHOLD_OVERRIDE": "abc"},
    {"THRESHOLD_OVERRIDE": "-1"},
    {"THRESHOLD_OVERRIDE": "1.5"},
    {"WINDOW_DAYS_OVERRIDE": "abc"},
    {"DEPARTURE_WINDOW_DAYS": "0"},
    {"DEPARTURE_WINDOW_DAYS": "-1"},
    {"DEPARTURE_WINDOW_DAYS": "1.5"},
])
def test_invalid_threshold_or_window_fails_before_gh(bad_env, tmp_path):
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(1_700_000_000)
    with pytest.raises(ValueError):
        run_once(
            bad_env,
            work_dir=str(tmp_path / "work"),
            client=http,
            sleep_fn=lambda s: None,
            gh_client=gh,
        )
    assert gh.calls == []
    assert http.requests == []


def test_select_candidates_window_and_dedupe():
    now_ts = 1_700_000_000
    items = [
        ListItem("a", "13800000001", now_ts, "r"),
        ListItem("b", "13800000002", now_ts + 86400, "r"),
        ListItem("c", "13800000003", now_ts - 1, "r"),
        ListItem("d", "13800000004", now_ts + 86401, "r"),
        ListItem("e", None, now_ts + 10, "r"),
        ListItem("f", "13800000006", None, "r"),
        ListItem("a", "13800000001", now_ts + 100, "r2"),
        ListItem("g", "13800000007", now_ts + 2 * 86400, "r"),
        ListItem("h", "13800000008", now_ts + 2 * 86400 + 1, "r"),
    ]
    chosen1 = select_candidates(items, now_ts, window_days=1)
    assert [i.pc_id for i in chosen1] == ["a", "b"]
    chosen2 = select_candidates(items, now_ts, window_days=2)
    assert [i.pc_id for i in chosen2] == ["a", "b", "d", "g"]


def test_first_run_departure_only_no_detail_requests(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.ajax_pages["index"] = (
        "<ul id='ShowPCList'>"
        + item_html("101", "13800000001", now_ts + 3600)
        + item_html("102", "13800000001", now_ts + 7200)
        + item_html("103", "13900000009", now_ts + 1800)
        + item_html("104", "13700000007", now_ts + 30 * 3600)
        + "</ul>"
    )

    # Explicit 1-day window excludes the +30h item
    summary = run_once(
        {"GITHUB_REPOSITORY": "owner/repo", "YEAR_THRESHOLD": "1", "DEPARTURE_WINDOW_DAYS": "1"},
        work_dir=str(tmp_path / "state"),
        client=http,
        sleep_fn=lambda s: None,
        gh_client=gh,
        now_ts=now_ts,
    )
    assert summary["window_days"] == 1
    assert summary["candidate_count"] == 3

    # Default 2-day window includes the +30h item
    gh2 = FakeGh(tmp_path / "gh2")
    http2 = FakeHttpClient(now_ts)
    http2.ajax_pages["index"] = http.ajax_pages["index"]
    summary2 = run_once(
        {"GITHUB_REPOSITORY": "owner/repo", "YEAR_THRESHOLD": "1"},
        work_dir=str(tmp_path / "state2"),
        client=http2,
        sleep_fn=lambda s: None,
        gh_client=gh2,
        now_ts=now_ts,
    )
    assert summary2["window_days"] == 2
    assert summary2["candidate_count"] == 4
    assert summary["new_count"] == 3
    assert summary["row_count"] == 3
    assert summary["uploaded_db"] is True
    assert summary["updated_json"] is True
    assert summary["suspect_count"] == 2

    uploaded_json = json.loads((gh.remote_dir / "suspect.json").read_text(encoding="utf-8"))
    assert set(uploaded_json["data"].keys()) == {"13800000001", "13900000009"}
    def minute_ts(t):
        return int(datetime.fromtimestamp(t, TZ_CN).replace(second=0, microsecond=0).timestamp())

    assert uploaded_json["data"]["13800000001"] == {"count": 2, "last": minute_ts(now_ts + 7200)}
    assert uploaded_json["data"]["13900000009"] == {"count": 1, "last": minute_ts(now_ts + 1800)}

    # Must NOT fetch any detail page URL or phone log endpoint; only list endpoints.
    for _, url, _ in http.requests:
        assert "PinCheInfo.php" not in url
        assert "AJAX_AddTelLog_New" not in url


def test_second_run_no_new_rows_no_uploads(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    html = "<ul id='ShowPCList'>" + item_html("201", "13800000001", now_ts + 3600) + "</ul>"

    def make_http():
        h = FakeHttpClient(now_ts)
        h.ajax_pages["index"] = html
        return h

    s1 = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "1"}, work_dir=str(tmp_path / "st"), client=make_http(), sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert s1["new_count"] == 1 and s1["uploaded_db"] is True

    gh.uploads.clear()
    s2 = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "1"}, work_dir=str(tmp_path / "st"), client=make_http(), sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert s2["new_count"] == 0
    assert s2["row_count"] == 1
    assert s2["uploaded_db"] is False
    assert s2["updated_json"] is False
    assert gh.uploads == []


def test_ajax_pagination_starts_at_6_until_nodata(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.ajax_pages["index"] = "<ul id='ShowPCList'></ul>"
    http.ajax_pages["6"] = item_html("301", "13800000001", now_ts + 3600)
    http.ajax_pages["7"] = item_html("302", "13900000002", now_ts + 3600)
    http.ajax_pages["8"] = "nodata"

    summary = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    ajax_post_pages = [d["page"] for (m, u, d) in http.requests if "Ajax_Info.php" in u and m == "POST"]
    assert ajax_post_pages == ["6", "7", "8"]
    assert summary["new_count"] == 2
    assert summary["suspect_count"] == 2


def test_index_fetch_failure_aborts_with_zero_uploads(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.index_responses = [FakeResponse(500, "err", now_ts), FakeResponse(500, "err", now_ts)]
    with pytest.raises(RuntimeError):
        run_once({"GITHUB_REPOSITORY": "o/r"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert gh.uploads == []
