import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Set

from db_store import init_db, serialize_suspect_json, verify_sqlite_file

STATE_TAG = "internal-state"
JSON_TAG = "latest"
SLOT_A = "data_a.db"
SLOT_B = "data_b.db"
CUR_FILE = "current.txt"
JSON_STATE_FILE = "json_state.txt"


class GhError(RuntimeError):
    pass


class GhClient:
    def __init__(self, repo: str, runner: Callable[..., Any] = subprocess.run) -> None:
        self.repo = repo
        self.runner = runner

    def _run(self, args, check=True):
        env = dict(os.environ)
        try:
            proc = self.runner(
                ["gh"] + list(args),
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
        except Exception as exc:
            raise GhError("gh command execution failed: {}".format(type(exc).__name__))
        if check and proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or "gh failed").strip()[:300]
            raise GhError("gh {} failed: {}".format(args[0], msg))
        return proc

    def release_assets(self, tag: str) -> Optional[Set[str]]:
        proc = self._run(["release", "view", tag, "-R", self.repo, "--json", "assets"], check=False)
        if proc.returncode == 0:
            try:
                payload = json.loads(proc.stdout or "{}")
                return {a["name"] for a in payload.get("assets", []) if "name" in a}
            except Exception as exc:
                raise GhError("cannot parse gh release view json: {}".format(exc))
        combined = ((proc.stderr or "") + " " + (proc.stdout or "")).lower()
        if "http 404" in combined or "release not found" in combined or "could not find release" in combined:
            return None
        raise GhError("cannot list release assets: {}".format((proc.stderr or "").strip()[:200]))

    def create_release(self, tag: str, prerelease: bool = False, latest_false: bool = False) -> None:
        args = ["release", "create", tag, "-R", self.repo, "--title", tag, "--notes", ""]
        if prerelease:
            args.append("--prerelease")
        if latest_false:
            args.append("--latest=false")
        self._run(args)

    def ensure_state_release(self) -> Set[str]:
        assets = self.release_assets(STATE_TAG)
        if assets is None:
            self.create_release(STATE_TAG, prerelease=True, latest_false=False)
            return set()
        return assets

    def download_asset(self, tag: str, asset_name: str, dest_dir: str) -> str:
        shutil.rmtree(dest_dir, ignore_errors=True)
        os.makedirs(dest_dir, exist_ok=True)
        self._run([
            "release", "download", tag, "-R", self.repo,
            "-p", asset_name, "--dir", dest_dir, "--clobber",
        ])
        local_path = os.path.join(dest_dir, asset_name)
        if not os.path.isfile(local_path):
            raise GhError("downloaded asset missing: {}".format(asset_name))
        return local_path

    def upload_asset(self, tag: str, local_path: str) -> None:
        if not os.path.isfile(local_path):
            raise GhError("upload file missing: {}".format(os.path.basename(local_path)))
        self._run(["release", "upload", tag, local_path, "--clobber", "-R", self.repo])


@dataclass
class RestoreResult:
    work_db_path: str
    cur_slot: str
    need_pointer_repair: bool
    remote_json_state: str


def _copy_verified_db(src_db: str, work_db_path: str) -> None:
    shutil.copyfile(src_db, work_db_path)
    if not verify_sqlite_file(work_db_path):
        raise RuntimeError("restored database failed integrity/posts check")


def restore_work_db(gh: GhClient, work_dir: str) -> RestoreResult:
    os.makedirs(work_dir, exist_ok=True)
    work_db_path = os.path.join(work_dir, "work.db")
    if os.path.exists(work_db_path):
        os.remove(work_db_path)

    remote_assets = gh.ensure_state_release()
    dl_dir = os.path.join(work_dir, "dl")

    has_cur = CUR_FILE in remote_assets
    has_a = SLOT_A in remote_assets
    has_b = SLOT_B in remote_assets

    if not has_cur and not has_a and not has_b:
        cur_slot = SLOT_A
        need_pointer_repair = False
        init_db(work_db_path)
    elif has_cur:
        cur_path = gh.download_asset(STATE_TAG, CUR_FILE, dl_dir)
        with open(cur_path, "r", encoding="utf-8") as f:
            cur_slot = f.read().strip()
        if cur_slot not in (SLOT_A, SLOT_B):
            raise RuntimeError("invalid current.txt slot pointer")
        if cur_slot not in remote_assets:
            raise RuntimeError("current.txt points to missing remote db asset")
        db_path = gh.download_asset(STATE_TAG, cur_slot, dl_dir)
        _copy_verified_db(db_path, work_db_path)
        need_pointer_repair = False
    elif has_a != has_b:
        cur_slot = SLOT_A if has_a else SLOT_B
        db_path = gh.download_asset(STATE_TAG, cur_slot, dl_dir)
        _copy_verified_db(db_path, work_db_path)
        need_pointer_repair = True
    else:
        raise RuntimeError("ambiguous remote state: both db slots exist without current.txt")

    if JSON_STATE_FILE in remote_assets:
        js_path = gh.download_asset(STATE_TAG, JSON_STATE_FILE, dl_dir)
        with open(js_path, "r", encoding="utf-8") as f:
            remote_json_state = f.read().strip()
    else:
        remote_json_state = ""

    return RestoreResult(
        work_db_path=work_db_path,
        cur_slot=cur_slot,
        need_pointer_repair=need_pointer_repair,
        remote_json_state=remote_json_state,
    )


def publish_results(
    gh: GhClient,
    work_db_path: str,
    cur_slot: str,
    need_pointer_repair: bool,
    remote_json_state: str,
    new_count: int,
    row_count: int,
    effective_threshold: int,
    force: bool,
    now_ts: int,
) -> Dict[str, bool]:
    work_parent = os.path.dirname(os.path.abspath(work_db_path))
    marker = "{}:{}".format(row_count, effective_threshold)
    should_update_json = bool(force) or (marker != remote_json_state)
    uploaded_db = False
    updated_json = False

    cur_local = os.path.join(work_parent, CUR_FILE)
    if new_count > 0:
        next_slot = SLOT_B if cur_slot == SLOT_A else SLOT_A
        slot_local = os.path.join(work_parent, next_slot)
        shutil.copyfile(work_db_path, slot_local)
        gh.upload_asset(STATE_TAG, slot_local)
        with open(cur_local, "w", encoding="utf-8") as f:
            f.write(next_slot)
        gh.upload_asset(STATE_TAG, cur_local)
        uploaded_db = True
    elif need_pointer_repair:
        with open(cur_local, "w", encoding="utf-8") as f:
            f.write(cur_slot)
        gh.upload_asset(STATE_TAG, cur_local)

    if should_update_json:
        json_local = os.path.join(work_parent, "suspect.json")
        raw = serialize_suspect_json(work_db_path, now_ts, effective_threshold)
        with open(json_local, "wb") as f:
            f.write(raw)

        json_assets = gh.release_assets(JSON_TAG)
        if json_assets is None:
            gh.create_release(JSON_TAG, prerelease=False, latest_false=True)
        gh.upload_asset(JSON_TAG, json_local)

        js_local = os.path.join(work_parent, JSON_STATE_FILE)
        with open(js_local, "w", encoding="utf-8") as f:
            f.write(marker)
        gh.upload_asset(STATE_TAG, js_local)
        updated_json = True

    return {"uploaded_db": uploaded_db, "updated_json": updated_json}
