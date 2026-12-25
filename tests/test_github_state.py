import json
import os
import shutil
from types import SimpleNamespace

import pytest

from db_store import init_db, insert_candidates, verify_sqlite_file
from github_state import (
    JSON_TAG,
    SLOT_A,
    SLOT_B,
    STATE_TAG,
    GhClient,
    GhError,
    publish_results,
    restore_work_db,
)


def make_valid_db(path):
    init_db(str(path))
    insert_candidates(str(path), [("1", "13800000001", 1000, 2000, "route")])
    return str(path)


class FakeGh:
    """Simulates remote releases and asset downloads/uploads using a local folder."""

    def __init__(self, tmp_path, assets=None, fail_download=None, fail_upload_tag=None):
        self.remote_dir = tmp_path / "remote"
        self.remote_dir.mkdir(parents=True, exist_ok=True)
        self.releases = set()
        self.assets = set(assets or set())
        self.uploads = []          # list of (tag, basename, local_path)
        self.calls = []
        self.fail_download = set(fail_download or set())
        self.fail_upload_tag = fail_upload_tag
        if assets:
            self.releases.add(STATE_TAG)

    def ensure_state_release(self):
        self.calls.append(("ensure_state_release",))
        if self.releases is None or STATE_TAG not in self.releases:
            self.releases.add(STATE_TAG)
            self.assets = set()
            return set()
        return set(self.assets)

    def release_assets(self, tag):
        self.calls.append(("release_assets", tag))
        if tag not in self.releases:
            return None
        if tag == STATE_TAG:
            return set(self.assets)
        return {p.name for p in self.remote_dir.glob("*") if p.name in ("suspect.json",)} if tag == JSON_TAG else set()

    def create_release(self, tag, prerelease=False, latest_false=False):
        self.calls.append(("create_release", tag, prerelease, latest_false))
        self.releases.add(tag)

    def download_asset(self, tag, asset_name, dest_dir):
        self.calls.append(("download_asset", tag, asset_name))
        if asset_name in self.fail_download:
            raise GhError("simulated network failure")
        src = self.remote_dir / asset_name
        if not src.exists():
            raise GhError("asset missing in fake remote")
        os.makedirs(dest_dir, exist_ok=True)
        dst = os.path.join(dest_dir, asset_name)
        shutil.copyfile(str(src), dst)
        return dst

    def upload_asset(self, tag, local_path):
        base = os.path.basename(local_path)
        self.uploads.append((tag, base, local_path))
        if self.fail_upload_tag == tag:
            raise GhError("simulated upload failure")
        assert base != "work.db", "must never upload work.db by filename"
        if tag == STATE_TAG:
            self.releases.add(STATE_TAG)
            self.assets.add(base)
        shutil.copyfile(local_path, str(self.remote_dir / base))


def seed_remote_files(gh, files):
    for name, src_path in files.items():
        shutil.copyfile(str(src_path), str(gh.remote_dir / name))


def test_gh_client_404_creates_prerelease_and_500_aborts():
    calls = []

    def runner_500(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 500 Internal Server Error")

    gh = GhClient("owner/repo", runner=runner_500)
    with pytest.raises(GhError):
        gh.ensure_state_release()
    assert not any("create" in c for c in calls)

    calls.clear()

    def runner_404_then_ok(cmd, **kwargs):
        calls.append(cmd)
        if "view" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="release not found")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    gh2 = GhClient("owner/repo", runner=runner_404_then_ok)
    assert gh2.ensure_state_release() == set()
    create_cmds = [c for c in calls if "create" in c]
    assert len(create_cmds) == 1
    assert "--prerelease" in create_cmds[0]
    assert "--draft" not in create_cmds[0]


def test_gh_client_latest_create_flags_and_download_stale_cleanup(tmp_path):
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"assets": []}), stderr="")

    gh = GhClient("owner/repo", runner=runner)
    gh.create_release(JSON_TAG, latest_false=True)
    assert "--latest=false" in calls[-1]
    assert "--draft" not in calls[-1]

    dest = tmp_path / "dl"
    dest.mkdir()
    stale = dest / "current.txt"
    stale.write_text(SLOT_A, encoding="utf-8")

    def runner_fail_download(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404 download error")

    gh_fail = GhClient("owner/repo", runner=runner_fail_download)
    with pytest.raises(GhError):
        gh_fail.download_asset(STATE_TAG, "current.txt", str(dest))
    assert not stale.exists()


def test_restore_branch_f_first_run(tmp_path):
    gh = FakeGh(tmp_path)
    res = restore_work_db(gh, str(tmp_path / "state"))
    assert os.path.isfile(res.work_db_path)
    assert verify_sqlite_file(res.work_db_path)
    assert res.cur_slot == SLOT_A
    assert res.need_pointer_repair is False
    assert res.remote_json_state == ""
    assert gh.uploads == []


def test_restore_branch_n_normal(tmp_path):
    src_db = make_valid_db(tmp_path / "remote_seed.db")
    seed = tmp_path / "seed"
    seed.mkdir()
    shutil.copyfile(src_db, str(seed / SLOT_B))
    (seed / "current.txt").write_text(SLOT_B, encoding="utf-8")
    (seed / "json_state.txt").write_text("1:1", encoding="utf-8")

    gh = FakeGh(tmp_path)
    gh.releases.add(STATE_TAG)
    gh.assets = {SLOT_B, "current.txt", "json_state.txt"}
    for name in gh.assets:
        shutil.copyfile(str(seed / name), str(gh.remote_dir / name))

    res = restore_work_db(gh, str(tmp_path / "state"))
    assert res.cur_slot == SLOT_B
    assert res.need_pointer_repair is False
    assert res.remote_json_state == "1:1"
    from db_store import insert_candidates
    nc, rc = insert_candidates(res.work_db_path, [("new1", "13900000009", 5000, 6000, "x")])
    assert (nc, rc) == (1, 2)


@pytest.mark.parametrize(
    "mode",
    ["ptr_download_fail", "db_download_fail", "bad_ptr_content", "ptr_missing_target", "bad_db_file"],
)
def test_restore_branch_n_failures_abort_without_uploads(tmp_path, mode):
    src_db = make_valid_db(tmp_path / "seed.db")
    bad_db = tmp_path / "bad.db"
    bad_db.write_text("corrupt", encoding="utf-8")

    gh = FakeGh(tmp_path)
    gh.releases.add(STATE_TAG)

    if mode == "ptr_download_fail":
        gh.assets = {SLOT_A, "current.txt"}
        seed_remote_files(gh, {SLOT_A: src_db})
        gh.fail_download.add("current.txt")
    elif mode == "db_download_fail":
        gh.assets = {SLOT_A, "current.txt"}
        seed_remote_files(gh, {SLOT_A: src_db})
        (gh.remote_dir / "current.txt").write_text(SLOT_A, encoding="utf-8")
        gh.fail_download.add(SLOT_A)
    elif mode == "bad_ptr_content":
        gh.assets = {SLOT_A, "current.txt"}
        seed_remote_files(gh, {SLOT_A: src_db})
        (gh.remote_dir / "current.txt").write_text("work.db", encoding="utf-8")
    elif mode == "ptr_missing_target":
        gh.assets = {"current.txt"}
        (gh.remote_dir / "current.txt").write_text(SLOT_B, encoding="utf-8")
    elif mode == "bad_db_file":
        gh.assets = {SLOT_A, "current.txt"}
        seed_remote_files(gh, {SLOT_A: bad_db})
        (gh.remote_dir / "current.txt").write_text(SLOT_A, encoding="utf-8")

    with pytest.raises(Exception):
        restore_work_db(gh, str(tmp_path / ("state_" + mode)))
    assert gh.uploads == []


def test_restore_branch_r1_and_pointer_repair_only(tmp_path):
    src_db = make_valid_db(tmp_path / "seed_b.db")
    gh = FakeGh(tmp_path)
    gh.releases.add(STATE_TAG)
    gh.assets = {SLOT_B}
    seed_remote_files(gh, {SLOT_B: src_db})

    res = restore_work_db(gh, str(tmp_path / "state"))
    assert res.cur_slot == SLOT_B
    assert res.need_pointer_repair is True

    out = publish_results(
        gh, res.work_db_path, res.cur_slot, res.need_pointer_repair, "1:1",
        new_count=0, row_count=1, effective_threshold=1, force=False, now_ts=10000,
    )
    assert out == {"uploaded_db": False, "updated_json": False}
    assert [(u[0], u[1]) for u in gh.uploads] == [(STATE_TAG, "current.txt")]
    assert (gh.remote_dir / "current.txt").read_text(encoding="utf-8") == SLOT_B


def test_restore_branch_r0_aborts(tmp_path):
    src_db = make_valid_db(tmp_path / "seed.db")
    gh = FakeGh(tmp_path)
    gh.releases.add(STATE_TAG)
    gh.assets = {SLOT_A, SLOT_B}
    seed_remote_files(gh, {SLOT_A: src_db, SLOT_B: src_db})
    with pytest.raises(Exception):
        restore_work_db(gh, str(tmp_path / "state"))
    assert gh.uploads == []


def test_publish_order_ab_slots_and_json_then_marker(tmp_path):
    src_db = make_valid_db(tmp_path / "cur_a.db")
    gh = FakeGh(tmp_path)
    gh.releases.add(STATE_TAG)
    gh.assets = {SLOT_A, "current.txt"}
    seed_remote_files(gh, {SLOT_A: src_db})
    (gh.remote_dir / "current.txt").write_text(SLOT_A, encoding="utf-8")
    work_db = make_valid_db(tmp_path / "state" / "work.db")
    insert_candidates(work_db, [("2", "13900000002", 5000, 6000, "r2")])

    out = publish_results(gh, work_db, SLOT_A, False, "1:1", 1, 2, 1, False, 999999)
    assert out == {"uploaded_db": True, "updated_json": True}
    upload_seq = [(t, b) for (t, b, _) in gh.uploads]
    assert upload_seq[0] == (STATE_TAG, SLOT_B)
    assert upload_seq[1] == (STATE_TAG, "current.txt")
    assert upload_seq[2] == (JSON_TAG, "suspect.json")
    assert upload_seq[3] == (STATE_TAG, "json_state.txt")
    assert (gh.remote_dir / "current.txt").read_text(encoding="utf-8") == SLOT_B
    assert (gh.remote_dir / "json_state.txt").read_text(encoding="utf-8") == "2:1"
    assert verify_sqlite_file(str(gh.remote_dir / SLOT_B))


def test_publish_marker_different_but_zero_new_only_uploads_json(tmp_path):
    work_db = make_valid_db(tmp_path / "state" / "work.db")
    gh = FakeGh(tmp_path)
    gh.releases.add(JSON_TAG)
    out = publish_results(gh, work_db, SLOT_A, False, "1:5", 0, 1, 10, False, 1234)
    assert out == {"uploaded_db": False, "updated_json": True}
    upload_seq = [(t, b) for (t, b, _) in gh.uploads]
    assert upload_seq == [(JSON_TAG, "suspect.json"), (STATE_TAG, "json_state.txt")]
    assert (gh.remote_dir / "json_state.txt").read_text(encoding="utf-8") == "1:10"


def test_publish_json_upload_failure_does_not_update_marker(tmp_path):
    work_db = make_valid_db(tmp_path / "state" / "work.db")
    gh = FakeGh(tmp_path, fail_upload_tag=JSON_TAG)
    with pytest.raises(GhError):
        publish_results(gh, work_db, SLOT_A, False, "old", 0, 1, 1, False, 1234)
    assert not (gh.remote_dir / "json_state.txt").exists()
