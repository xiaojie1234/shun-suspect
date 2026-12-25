import json
import urllib.parse
from datetime import datetime, timedelta
from email.utils import format_datetime

import pytest

from parser import TZ_CN, ListItem
from scraper import (
    USER_AGENT,
    resolve_config,
    run_once,
    select_candidates,
)
from test_github_state import FakeGh


def dt_str(ts, fmt="%Y-%m-%d %H:%M:%S"):
    return datetime.fromtimestamp(ts, TZ_CN).strftime(fmt)


class FakeResponse:
    def __init__(self, status_code, text, date_ts):
        self.status_code = status_code
        self.text = text
        self.headers = {"Date": format_datetime(datetime.fromtimestamp(date_ts, TZ_CN))}


class FakeHttpClient:
    def __init__(self, now_ts):
        self.now_ts = now_ts
        self.requests = []
        self.index_responses = []   # optional list of FakeResponse or Exception queue
        self.ajax_pages = {}        # page_str -> str html or "nodata"
        self.details = {}           # pc_id -> FakeResponse or callable

    def request(self, method, url, data=None, **kwargs):
        self.requests.append((method, url, dict(data or {})))
        if url.startswith("https://pc.514200.com/index.php"):
            if self.index_responses:
                item = self.index_responses.pop(0)
            else:
                item = self.ajax_pages.get("index", FakeResponse(200, "<ul id='ShowPCList'></ul>", self.now_ts))
            if isinstance(item, Exception):
                raise item
            if isinstance(item, str):
                return FakeResponse(200, item, self.now_ts)
            return item

        if "Ajax_Info.php" in url:
            page = str((data or {}).get("page", ""))
            body = self.ajax_pages.get(page, "nodata")
            return FakeResponse(200, body, self.now_ts)

        if "PinCheInfo.php" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            pid = (qs.get("PCID") or [""])[0]
            item = self.details.get(pid)
            if item is None:
                return FakeResponse(500, "no stub", self.now_ts)
            if isinstance(item, Exception):
                raise item
            if callable(item):
                item = item()
            return item

        raise AssertionError("unexpected URL: " + url)


def item_html(pc_id, phone, dep_ts):
    dep_text = dt_str(dep_ts, "%Y-%m-%d %H:%M") + "出发"
    tel = "tel:{}".format(phone) if phone else "javascript:viod();"
    return (
        '<a href="PinCheInfo.php?PCID={0}"><li>'
        '<div class="way"><span class="FindCar">车找人</span> 广州 → 大埔</div>'
        '<div class="time">{1}</div>'
        '<a class="tel" href="{2}" id="ViewContact{0}">拨号</a>'
        '</li></a>'
    ).format(pc_id, dep_text, tel)


def detail_html(pub_ts):
    return "<table><tr><th>发布时间：</th><td>{}</td></tr></table>".format(dt_str(pub_ts))


def test_resolve_config_defaults_and_overrides():
    assert resolve_config({}) == (False, 1)
    assert resolve_config({"FORCE": "TRUE", "THRESHOLD_OVERRIDE": " 5 "}) == (True, 5)


@pytest.mark.parametrize("bad", ["abc", "-1", "1.5"])
def test_invalid_threshold_override_fails_before_gh(bad, tmp_path):
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(1_700_000_000)
    with pytest.raises(ValueError):
        run_once(
            {"THRESHOLD_OVERRIDE": bad},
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
    ]
    chosen = select_candidates(items, now_ts)
    assert [i.pc_id for i in chosen] == ["a", "b"]


def test_first_run_end_to_end_with_threshold(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    pub_now = dt_str(now_ts)
    http.ajax_pages["index"] = (
        "<ul id='ShowPCList'>"
        + item_html("101", "13800000001", now_ts + 3600)
        + item_html("102", "13800000001", now_ts + 7200)
        + item_html("103", "13900000009", now_ts + 1800)
        + item_html("104", "13700000007", now_ts + 30 * 3600)
        + "</ul>"
    )
    http.details = {
        "101": FakeResponse(200, "<table><tr><th>发布时间：</th><td>{}</td></tr></table>".format(pub_now), now_ts),
        "102": FakeResponse(200, "<table><tr><th>发布时间：</th><td>{}</td></tr></table>".format(pub_now), now_ts),
        "103": FakeResponse(200, "<table><tr><th>发布时间</th><td>{}</td></tr></table>".format(pub_now), now_ts),
        "104": FakeResponse(200, detail_html(now_ts), now_ts),
    }

    summary = run_once(
        {"GITHUB_REPOSITORY": "owner/repo", "YEAR_THRESHOLD": "1"},
        work_dir=str(tmp_path / "state"),
        client=http,
        sleep_fn=lambda s: None,
        gh_client=gh,
        now_ts=now_ts,
    )
    assert summary["candidate_count"] == 3
    assert summary["detail_ok_count"] == 3
    assert summary["new_count"] == 3
    assert summary["row_count"] == 3
    assert summary["uploaded_db"] is True
    assert summary["updated_json"] is True

    uploaded_json = json.loads((gh.remote_dir / "suspect.json").read_text(encoding="utf-8"))
    assert set(uploaded_json["data"].keys()) == {"13800000001", "13900000009"}
    assert uploaded_json["data"]["13800000001"]["count"] == 2
    assert uploaded_json["data"]["13900000009"]["count"] == 1
    assert summary["suspect_count"] == 2

    assert "current.txt" in gh.assets and "json_state.txt" in gh.assets
    assert "data_a.db" in gh.assets or "data_b.db" in gh.assets
    assert "work.db" not in gh.assets

    detail_urls = [u for (m, u, _) in http.requests if "PinCheInfo.php" in u]
    assert not any("PCID=104" in u for u in detail_urls), "out-of-window item must not fetch detail"
    assert not any("AJAX_AddTelLog_New" in u for (_, u, _) in http.requests)


def test_second_run_no_new_rows_no_uploads(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    base_html = "<ul id='ShowPCList'>" + item_html("201", "13800000001", now_ts + 3600) + "</ul>"

    def make_http():
        h = FakeHttpClient(now_ts)
        h.ajax_pages["index"] = base_html
        h.details["201"] = FakeResponse(200, detail_html(now_ts), now_ts)
        return h

    s1 = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=make_http(), sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert s1["new_count"] == 1 and s1["uploaded_db"] is True

    gh.uploads.clear()
    http2 = make_http()
    s2 = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=http2, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert s2["new_count"] == 0
    assert s2["row_count"] == 1
    assert s2["uploaded_db"] is False
    assert s2["updated_json"] is False
    assert gh.uploads == []
    assert len([u for (_, u, _) in http2.requests if "PinCheInfo.php" in u]) == 1


def test_ajax_pagination_starts_at_6_until_nodata(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.ajax_pages["index"] = "<ul id='ShowPCList'></ul>"
    http.ajax_pages["6"] = item_html("301", "13800000001", now_ts + 3600)
    http.ajax_pages["7"] = item_html("302", "13900000002", now_ts + 3600)
    http.ajax_pages["8"] = "nodata"
    http.details["301"] = FakeResponse(200, detail_html(now_ts), now_ts)
    http.details["302"] = FakeResponse(200, detail_html(now_ts), now_ts)

    run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    ajax_post_pages = [d["page"] for (m, u, d) in http.requests if "Ajax_Info.php" in u and m == "POST"]
    assert ajax_post_pages == ["6", "7", "8"]


def test_detail_failure_retries_and_skips_bad_publish_time(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.ajax_pages["index"] = (
        "<ul id='ShowPCList'>"
        + item_html("401", "13800000001", now_ts + 3600)
        + item_html("402", "13900000002", now_ts + 3600)
        + item_html("403", "13700000003", now_ts + 3600)
        + "</ul>"
    )
    http.details["401"] = FakeResponse(500, "err", now_ts)
    http.details["402"] = FakeResponse(200, "<table><tr><th>发布时间：</th><td>bad</td></tr></table>", now_ts)
    http.details["403"] = FakeResponse(200, detail_html(now_ts), now_ts)

    summary = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert summary["new_count"] == 1
    assert summary["detail_ok_count"] == 1

    detail_reqs = [u for (_, u, _) in http.requests if "PinCheInfo.php" in u]
    assert len([u for u in detail_reqs if "PCID=401" in u]) == 3
    assert len([u for u in detail_reqs if "PCID=402" in u]) == 3
    assert len([u for u in detail_reqs if "PCID=403" in u]) == 1


def test_circuit_breaker_after_5_failed_candidates(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    html = "<ul id='ShowPCList'>" + "".join(item_html(str(500 + i), "138000000{:02d}".format(i), now_ts + 3600) for i in range(8)) + "</ul>"
    http.ajax_pages["index"] = html
    for i in range(8):
        http.details[str(500 + i)] = FakeResponse(500, "boom", now_ts)

    summary = run_once({"GITHUB_REPOSITORY": "o/r", "YEAR_THRESHOLD": "0"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    detail_ids = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["PCID"][0] for (_, u, _) in http.requests if "PinCheInfo.php" in u]
    assert set(detail_ids) == {"500", "501", "502", "503", "504"}
    assert summary["detail_ok_count"] == 0
    assert summary["new_count"] == 0


def test_index_fetch_failure_aborts_with_zero_uploads(tmp_path):
    now_ts = 1_700_000_000
    gh = FakeGh(tmp_path)
    http = FakeHttpClient(now_ts)
    http.index_responses = [FakeResponse(500, "err", now_ts), FakeResponse(500, "err", now_ts)]
    with pytest.raises(RuntimeError):
        run_once({"GITHUB_REPOSITORY": "o/r"}, work_dir=str(tmp_path / "st"), client=http, sleep_fn=lambda s: None, gh_client=gh, now_ts=now_ts)
    assert gh.uploads == []
