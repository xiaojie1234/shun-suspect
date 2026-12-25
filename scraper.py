import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from db_store import build_suspect_dict, insert_candidates
from github_state import GhClient, publish_results, restore_work_db
from parser import (
    TZ_CN,
    ListItem,
    parse_detail_publish_ts,
    parse_list_items,
)

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7 Build/TQ3A.230805.001) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.6099.144 Mobile Safari/537.36; "
    "QianFan;dabuwang;Android;Pixel7Google33;4.5"
)

BASE_URL = "https://pc.514200.com"
AJAX_LIST_URL = BASE_URL + "/inc/Ajax_Info.php?T=1&SearchStartPlace=&SearchToPlace=&OrderBy="


def make_http_client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(20.0, connect=10.0),
        follow_redirects=True,
    )


def basis_from_headers(headers: Mapping[str, str]) -> datetime:
    raw = headers.get("Date") or headers.get("date")
    if raw:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(TZ_CN)
        except Exception:
            pass
    return datetime.now(TZ_CN)


def _pause(sleep_fn: Callable[[float], None]) -> None:
    sleep_fn(random.uniform(1.0, 2.0))


def _request_ok(client: Any, method: str, url: str, data: Optional[Dict[str, str]] = None) -> Any:
    if method == "POST":
        resp = client.request(method, url, data=data)
    else:
        resp = client.request(method, url)
    if not (200 <= resp.status_code < 300):
        raise RuntimeError("HTTP {}".format(resp.status_code))
    return resp


def fetch_list_batches(client: Any, sleep_fn: Callable[[float], None]) -> List[Tuple[str, datetime]]:
    batches = []
    index_resp = None
    for attempt in range(2):
        if attempt > 0:
            sleep_fn(3.0)
        try:
            index_resp = _request_ok(client, "GET", BASE_URL + "/index.php?T=1")
            break
        except Exception:
            index_resp = None
    if index_resp is None:
        raise RuntimeError("failed to fetch index.php list page")

    batches.append((index_resp.text, basis_from_headers(index_resp.headers)))

    page_param = 6
    ajax_batches = 0
    max_batches = 30
    while ajax_batches < max_batches:
        _pause(sleep_fn)
        ajax_resp = None
        for attempt in range(3):
            if attempt > 0:
                sleep_fn(3.0)
            try:
                ajax_resp = _request_ok(client, "POST", AJAX_LIST_URL, data={"page": str(page_param)})
                break
            except Exception:
                ajax_resp = None
        ajax_batches += 1
        if ajax_resp is None:
            break
        if ajax_resp.text.strip() == "nodata":
            break
        batches.append((ajax_resp.text, basis_from_headers(ajax_resp.headers)))
        page_param += 1

    if ajax_batches >= max_batches:
        print("WARN: reached max ajax batches limit (30)")
    return batches


def select_candidates(items: List[ListItem], now_ts: int) -> List[ListItem]:
    result = []
    batch_seen_ids = set()
    for item in items:
        if item.phone is None or item.departure_at is None:
            continue
        if not (now_ts <= item.departure_at <= now_ts + 86400):
            continue
        if item.pc_id in batch_seen_ids:
            continue
        batch_seen_ids.add(item.pc_id)
        result.append(item)
    return result


def fetch_new_details(
    client: Any,
    candidates: List[ListItem],
    sleep_fn: Callable[[float], None],
) -> List[Tuple[str, int]]:
    pairs = []
    consecutive_failures = 0
    for item in candidates:
        publish_ts = None
        for attempt in range(3):
            _pause(sleep_fn)
            if attempt > 0:
                sleep_fn(3.0)
            try:
                resp = _request_ok(client, "GET", BASE_URL + "/PinCheInfo.php?PCID=" + item.pc_id)
                publish_ts = parse_detail_publish_ts(resp.text)
            except Exception:
                publish_ts = None
            if publish_ts is not None:
                break

        if publish_ts is not None:
            pairs.append((item.pc_id, publish_ts))
            consecutive_failures = 0
        else:
            consecutive_failures += 1
            if consecutive_failures >= 5:
                print("WARN: circuit breaker triggered after 5 consecutive detail failures")
                break
    return pairs


def resolve_config(env: Mapping[str, str]) -> Tuple[bool, int]:
    force = env.get("FORCE", "").strip().lower() == "true"
    override = env.get("THRESHOLD_OVERRIDE", "").strip()
    raw_threshold = override if override else env.get("YEAR_THRESHOLD", "1")
    try:
        threshold = int(raw_threshold.strip())
    except Exception as exc:
        raise ValueError("invalid YEAR_THRESHOLD value") from exc
    if threshold < 0:
        raise ValueError("YEAR_THRESHOLD must be >= 0")
    return force, threshold


def _run_pipeline(
    client: Any,
    gh: Any,
    force: bool,
    effective_threshold: int,
    work_dir: str,
    sleep_fn: Callable[[float], None],
    now_ts: int,
) -> Dict[str, Any]:
    restore = restore_work_db(gh, work_dir)
    batches = fetch_list_batches(client, sleep_fn)
    all_items = []
    for html_text, basis in batches:
        all_items.extend(parse_list_items(html_text, basis))

    candidates = select_candidates(all_items, now_ts)
    detail_pairs = fetch_new_details(client, candidates, sleep_fn)
    item_by_id = {c.pc_id: c for c in candidates}
    rows = []
    for pc_id, pub_ts in detail_pairs:
        c = item_by_id[pc_id]
        rows.append((c.pc_id, c.phone, pub_ts, c.departure_at, c.route_text))

    new_count, row_count = insert_candidates(restore.work_db_path, rows)
    pub_result = publish_results(
        gh=gh,
        work_db_path=restore.work_db_path,
        cur_slot=restore.cur_slot,
        need_pointer_repair=restore.need_pointer_repair,
        remote_json_state=restore.remote_json_state,
        new_count=new_count,
        row_count=row_count,
        effective_threshold=effective_threshold,
        force=force,
        now_ts=now_ts,
    )

    summary = {
        "now_ts": now_ts,
        "list_batches": len(batches),
        "candidate_count": len(candidates),
        "detail_ok_count": len(detail_pairs),
        "new_count": new_count,
        "row_count": row_count,
        "effective_threshold": effective_threshold,
        "force": force,
        "uploaded_db": pub_result["uploaded_db"],
        "updated_json": pub_result["updated_json"],
        "suspect_count": len(build_suspect_dict(restore.work_db_path, now_ts, effective_threshold)["data"]),
    }
    print("SUMMARY " + json.dumps(summary, sort_keys=True))
    return summary


def run_once(
    env: Mapping[str, str],
    work_dir: str = "state",
    client: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    gh_client: Any = None,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    force, effective_threshold = resolve_config(env)
    run_now_ts = int(now_ts) if now_ts is not None else int(time.time())

    gh = gh_client
    if gh is None:
        repo = env.get("GITHUB_REPOSITORY") or os.environ.get("GITHUB_REPOSITORY")
        if not repo:
            raise ValueError("missing GITHUB_REPOSITORY")
        gh = GhClient(repo=repo)

    if client is not None:
        return _run_pipeline(client, gh, force, effective_threshold, work_dir, sleep_fn, run_now_ts)

    with make_http_client() as owned_client:
        return _run_pipeline(owned_client, gh, force, effective_threshold, work_dir, sleep_fn, run_now_ts)


def main() -> int:
    try:
        run_once(dict(os.environ))
        return 0
    except Exception as exc:
        print("ERROR:", type(exc).__name__, str(exc)[:300])
        return 1


if __name__ == "__main__":
    sys.exit(main())
