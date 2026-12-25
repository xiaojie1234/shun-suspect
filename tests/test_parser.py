from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from parser import (
    TZ_CN,
    normalize_phone,
    parse_departure_ts,
    parse_detail_publish_ts,
    parse_list_items,
    parse_publish_ts,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def ts(y, m, d, hh=0, mm=0, ss=0):
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=TZ_CN).timestamp())


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("tel:+86 138-0000-0000", "13800000000"),
        ("tel:13912345678", "13912345678"),
        ("javascript:viod();", None),
        ("138****0000", None),
        ("12345", None),
        ("tel:8613800001234", "13800001234"),
        ("tel:138000012345", None),
    ],
)
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("今天09:30 出发", ts(2026, 12, 25, 9, 30)),
        ("明天09:00", ts(2026, 12, 26, 9, 0)),
        ("后天12:00", ts(2026, 12, 27, 12, 0)),
        ("2026-12-31 12:20出发", ts(2026, 12, 31, 12, 20)),
        ("1月2日上午9点", ts(2027, 1, 2, 9, 0)),
        ("12月25日下午3点15分", ts(2026, 12, 25, 15, 15)),
        ("今天25:00", None),
        ("", None),
        ("时间可商量", None),
    ],
)
def test_parse_departure_ts_formats(raw, expected):
    basis = datetime(2026, 12, 25, 10, 0, tzinfo=TZ_CN)
    assert parse_departure_ts(raw, basis) == expected


def test_parse_departure_ts_basis_converts_to_beijing_date():
    utc_basis = datetime(2026, 12, 24, 17, 0, tzinfo=timezone.utc)
    assert parse_departure_ts("今天08:00 出发", utc_basis) == ts(2026, 12, 25, 8, 0)


def test_parse_publish_ts():
    assert parse_publish_ts("发布：2026-12-24 12:12:05") == ts(2026, 12, 24, 12, 12, 5)
    assert parse_publish_ts("abc") is None


def test_parse_list_items_outer_anchor_structure():
    basis = datetime(2026, 12, 25, 10, 0, tzinfo=TZ_CN)
    items = parse_list_items(fixture_text("list_outer_anchor.html"), basis)
    by_id = {i.pc_id: i for i in items}
    assert set(by_id) == {"1001", "1002", "1004"}
    assert by_id["1001"].phone == "13800000001"
    assert by_id["1001"].departure_at == ts(2026, 12, 26, 9, 0)
    assert "广州" in by_id["1001"].route_text
    assert "\n" not in by_id["1001"].route_text
    assert by_id["1002"].phone == "13900000002"
    assert by_id["1004"].phone is None
    assert by_id["1004"].departure_at == ts(2026, 12, 25, 22, 0)


def test_parse_list_items_inner_anchor_structure():
    basis = datetime(2026, 12, 25, 10, 0, tzinfo=TZ_CN)
    items = parse_list_items(fixture_text("list_inner_anchor.html"), basis)
    assert len(items) == 1
    assert items[0].pc_id == "2001"
    assert items[0].phone == "13811112222"


@pytest.mark.parametrize(
    "html",
    [
        '<table><tr><th>手机：</th><td>138****0001</td></tr></table>',
        '<table><tr><th>发布时间</th><td>abc</td></tr></table>',
        '<table><tr><th>出发时间：</th><td>2026-12-26 08:00:00</td></tr></table>',
    ],
)
def test_detail_publish_time_variants(html):
    assert parse_detail_publish_ts(html) is None


def test_detail_publish_time_th_without_colon():
    html = '<table><tr><th> 发布时间 </th><td>2026-12-25 09:28:59</td></tr></table>'
    assert parse_detail_publish_ts(html) == ts(2026, 12, 25, 9, 28, 59)
