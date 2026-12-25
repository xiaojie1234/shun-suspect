import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from bs4 import BeautifulSoup

TZ_CN = timezone(timedelta(hours=8))

_ABS_RE = re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})")
_REL_RE = re.compile(r"(今天|明天|后天)\s*(\d{1,2}):(\d{2})")
_MD_RE = re.compile(r"(\d{1,2})月(\d{1,2})日\s*(上午|下午|晚上)?\s*(\d{1,2})点(?:(\d{1,2})分)?")
_PUB_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{1,2}):(\d{1,2})")
_VIEW_ID_RE = re.compile(r"ViewContact(\d+)")
_PCID_RE = re.compile(r"PCID=(\d+)", re.IGNORECASE)
_ADDLOG_RE = re.compile(r"AddViewLog\('',\s*'(\d+)'\)")


@dataclass(frozen=True)
class ListItem:
    pc_id: str
    phone: Optional[str]
    departure_at: Optional[int]
    route_text: str


def normalize_phone(raw: str) -> Optional[str]:
    if not raw:
        return None
    text = raw.strip()
    if text.lower().startswith("tel:"):
        text = text[4:]
    digits = re.sub(r"\D", "", text)
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits if len(digits) == 11 and digits.isdigit() else None


def _safe_ts(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> Optional[int]:
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=TZ_CN)
    except ValueError:
        return None
    return int(dt.timestamp())


def parse_departure_ts(raw: str, basis: datetime) -> Optional[int]:
    if not raw:
        return None
    if basis.tzinfo is None:
        basis = basis.replace(tzinfo=TZ_CN)
    basis_cn = basis.astimezone(TZ_CN)

    m = _ABS_RE.search(raw)
    if m:
        y, mo, d, h, mi = (int(g) for g in m.groups())
        return _safe_ts(y, mo, d, h, mi)

    m = _REL_RE.search(raw)
    if m:
        days = {"明天": 1, "后天": 2}.get(m.group(1), 0)
        target_date = (basis_cn + timedelta(days=days)).date()
        return _safe_ts(target_date.year, target_date.month, target_date.day, int(m.group(2)), int(m.group(3)))

    m = _MD_RE.search(raw)
    if m:
        month = int(m.group(1))
        day = int(m.group(2))
        period = m.group(3)
        hour = int(m.group(4))
        minute = int(m.group(5) or 0)
        if period in ("下午", "晚上") and hour < 12:
            hour += 12
        elif period == "上午" and hour == 12:
            hour = 0
        candidates = []
        for year in (basis_cn.year - 1, basis_cn.year, basis_cn.year + 1):
            try:
                candidates.append(datetime(year, month, day, hour, minute, tzinfo=TZ_CN))
            except ValueError:
                continue
        if not candidates:
            return None
        chosen = min(candidates, key=lambda c: abs((c.date() - basis_cn.date()).days))
        return int(chosen.timestamp())

    return None


def parse_publish_ts(raw: str) -> Optional[int]:
    if not raw:
        return None
    m = _PUB_RE.search(raw)
    if not m:
        return None
    y, mo, d, h, mi, s = (int(g) for g in m.groups())
    return _safe_ts(y, mo, d, h, mi, s)


def _extract_pc_id(li) -> Optional[str]:
    tel_link = li.select_one("a.tel") or li.select_one("a[id^='ViewContact']")
    if tel_link is not None:
        m = _VIEW_ID_RE.search(tel_link.get("id") or "")
        if m:
            return m.group(1)

    parent_a = li.find_parent("a", href=_PCID_RE)
    inner_a = li.select_one("a[href*='PinCheInfo.php']")
    for a in (parent_a, inner_a):
        if a is not None:
            m = _PCID_RE.search(a.get("href") or "")
            if m:
                return m.group(1)

    m = _ADDLOG_RE.search(str(li))
    return m.group(1) if m else None


def _is_car_find_people(way) -> bool:
    if way.select_one(".FindCar") is not None:
        return True
    text = way.get_text(" ", strip=True)
    if any(k in text for k in ("人找车", "车找货", "货找车")):
        return False
    return "车找人" in text


def parse_list_items(html: str, basis: datetime) -> List[ListItem]:
    soup = BeautifulSoup(html, "html.parser")
    result = []
    seen_ids = set()
    for li in soup.find_all("li"):
        way = li.select_one(".way")
        if way is None or not _is_car_find_people(way):
            continue
        pc_id = _extract_pc_id(li)
        if not pc_id or pc_id in seen_ids:
            continue
        seen_ids.add(pc_id)

        phone = None
        for a in li.find_all("a"):
            href = a.get("href") or ""
            if href.lower().startswith("tel:"):
                phone = normalize_phone(href)
                break

        time_div = li.select_one("div.time")
        dep_raw = time_div.get_text(" ", strip=True) if time_div is not None else ""
        departure_at = parse_departure_ts(dep_raw, basis)

        route_text = " ".join(way.get_text(" ", strip=True).split())[:200]
        result.append(ListItem(pc_id=pc_id, phone=phone, departure_at=departure_at, route_text=route_text))
    return result


def parse_detail_publish_ts(html: str) -> Optional[int]:
    soup = BeautifulSoup(html, "html.parser")
    for th in soup.find_all("th"):
        label = th.get_text(strip=True).rstrip("：:").strip()
        if label == "发布时间":
            tr = th.find_parent("tr")
            td = tr.find("td") if tr is not None else None
            if td is None:
                return None
            return parse_publish_ts(td.get_text(" ", strip=True))
    return None
