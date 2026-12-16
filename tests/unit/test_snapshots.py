"""Unit tests for the ADR 0034 snapshot lane (no network, runner injected)."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest

from dokploy_wizard.snapshots import contabo
from dokploy_wizard.snapshots.base import (
    CONTABO_API_ENV_KEYS,
    CONTABO_ENV_KEYS,
    QUOTA_STORE_FILENAME,
    SnapshotInfo,
    SnapshotProvider,
    SnapshotProviderError,
    derive_shape,
    env_max_slots,
    parse_snapshot_cap,
    plan_pruning,
    read_max_snapshots,
    resolve_provider,
    snapshot_name,
    write_max_snapshots,
)
from dokploy_wizard.snapshots.contabo import (
    CNTB_ENV_CLIENT_ID,
    CNTB_ENV_CLIENT_SECRET,
    CNTB_ENV_PASSWORD,
    CNTB_ENV_USER,
    CntbProvider,
    SnapshotPassReceipt,
    install_cntb,
    render_snapshot_units,
    run_snapshot_pass,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

Responder = Callable[[list[str], int], tuple[int, str, str]]


def _ok(argv: list[str], index: int) -> tuple[int, str, str]:
    return 0, "", ""


class FakeRunner:
    """Records argv/env per call and answers from a responder (no network)."""

    def __init__(self, responder: Responder = _ok) -> None:
        self._responder = responder
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []

    def __call__(
        self,
        argv: object,
        *,
        capture_output: bool = False,
        text: bool = False,
        env: dict[str, str] | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        argv_list = [str(part) for part in argv]  # type: ignore[attr-defined]
        self.calls.append(argv_list)
        self.envs.append(env)
        rc, out, err = self._responder(argv_list, len(self.calls))
        return subprocess.CompletedProcess(argv_list, rc, out, err)


def _snap(snapshot_id: str, days_ago: float) -> SnapshotInfo:
    return SnapshotInfo(
        id=snapshot_id,
        name=f"dw-{snapshot_id}",
        created_at=NOW - timedelta(days=days_ago),
    )


# ---------------------------------------------------------------------------
# plan_pruning (GFS shape)
# ---------------------------------------------------------------------------


def test_plan_pruning_empty_input() -> None:
    plan = plan_pruning((), now=NOW)
    assert plan.keep == () and plan.delete == ()


@pytest.mark.parametrize("count", range(9))
def test_plan_pruning_partitions_every_snapshot(count: int) -> None:
    snaps = tuple(_snap(f"s{day}", day + 1) for day in range(count))
    plan = plan_pruning(snaps, now=NOW)
    assert len(plan.keep) + len(plan.delete) == count
    assert {s.id for s in plan.keep} & {s.id for s in plan.delete} == set()
    # Deterministic newest-first ordering in both buckets.
    for bucket in (plan.keep, plan.delete):
        assert bucket == tuple(sorted(bucket, key=lambda s: (s.created_at, s.id), reverse=True))
    if count and plan.keep:
        assert plan.keep[0] == max(snaps, key=lambda s: s.created_at)


def test_plan_pruning_steady_state_five_slots_all_kept() -> None:
    snaps = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3), _snap("s8", 8), _snap("s15", 15))
    plan = plan_pruning(snaps, now=NOW)
    assert plan.delete == ()
    assert [s.id for s in plan.keep] == ["s1", "s2", "s3", "s8", "s15"]


def test_plan_pruning_sixth_20d_dropped_when_anchor_slots_full() -> None:
    snaps = (
        _snap("s1", 1),
        _snap("s2", 2),
        _snap("s3", 3),
        _snap("s8", 8),
        _snap("s15", 15),
        _snap("s20", 20),
    )
    plan = plan_pruning(snaps, now=NOW)
    assert [s.id for s in plan.keep] == ["s1", "s2", "s3", "s8", "s15"]
    assert [s.id for s in plan.delete] == ["s20"]


def test_plan_pruning_20d_kept_when_anchor_slot_free() -> None:
    # No ~15d row: the 20d snapshot fills the second anchor slot instead.
    snaps = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3), _snap("s8", 8), _snap("s20", 20))
    plan = plan_pruning(snaps, now=NOW)
    assert plan.delete == ()


def test_plan_pruning_one_very_old_snapshot_serves_both_anchors() -> None:
    snaps = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3), _snap("s40", 40))
    plan = plan_pruning(snaps, now=NOW, weekly_anchor_days=(7, 14))
    assert plan.delete == ()  # s40 answers anchor 7 and its age also covers 14.


def test_plan_pruning_anchor_days_deduped() -> None:
    snaps = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3), _snap("s9", 9), _snap("s20", 20))
    deduped = plan_pruning(snaps, now=NOW, weekly_anchor_days=(7, 7, 14))
    plain = plan_pruning(snaps, now=NOW, weekly_anchor_days=(7, 14))
    assert deduped == plain
    # Anchor 7 takes s9 (first row >= 7d scanning newest->oldest); anchor 14
    # finds s9 short and takes s20 — nothing is deleted at quota 3+2.
    assert deduped.delete == ()


def test_plan_pruning_zero_daily_keep_no_anchors_deletes_everything() -> None:
    snaps = (_snap("s1", 1), _snap("s2", 2))
    plan = plan_pruning(snaps, now=NOW, daily_keep=0, weekly_anchor_days=())
    assert plan.keep == ()
    assert [s.id for s in plan.delete] == ["s1", "s2"]


# ---------------------------------------------------------------------------
# snapshot_name / resolve_provider
# ---------------------------------------------------------------------------


def test_snapshot_name_uses_utc_date() -> None:
    assert snapshot_name(NOW) == "dw-2026-06-15"
    # 00:30 in UTC+9 is still the previous UTC day.
    shifted = datetime(2026, 6, 15, 0, 30, tzinfo=timezone(timedelta(hours=9)))
    assert snapshot_name(shifted) == "dw-2026-06-14"


def _full_values() -> dict[str, str]:
    return {
        "SNAPSHOT_PROVIDER": "contabo",
        "CONTABO_API_CLIENT_ID": "cid",
        "CONTABO_API_CLIENT_SECRET": "csecret",
        "CONTABO_API_USERNAME": "api-user",
        "CONTABO_API_PASSWORD": "pw",
        "CONTABO_INSTANCE_ID": "123456",
    }


def test_resolve_provider_contabo_builds_provider() -> None:
    provider = resolve_provider(_full_values())
    assert isinstance(provider, CntbProvider)
    assert isinstance(provider, SnapshotProvider)


def test_contabo_watch_set_is_api_keys_plus_instance_pin() -> None:
    """The lane's full watch list (inference trigger, ops-lane ignore set) is
    exactly the four required credentials plus the optional instance pin."""
    assert CONTABO_ENV_KEYS == (*CONTABO_API_ENV_KEYS, "CONTABO_INSTANCE_ID")


@pytest.mark.parametrize("key", CONTABO_API_ENV_KEYS)
def test_resolve_provider_names_every_missing_key(key: str) -> None:
    values = _full_values()
    del values[key]
    with pytest.raises(ValueError, match=key):
        resolve_provider(values)
    blank = _full_values()
    blank[key] = "   "
    with pytest.raises(ValueError, match=key):
        resolve_provider(blank)


def test_resolve_provider_unknown_provider_rejected() -> None:
    values = _full_values() | {"SNAPSHOT_PROVIDER": "digitalocean"}
    with pytest.raises(ValueError, match="contabo"):
        resolve_provider(values)


@pytest.mark.parametrize("raw", ["", "   "])
def test_resolve_provider_blank_provider_means_lane_off(raw: str) -> None:
    assert resolve_provider({"SNAPSHOT_PROVIDER": raw}) is None


def test_resolve_provider_unset_provider_means_lane_off() -> None:
    assert resolve_provider({}) is None


# ---------------------------------------------------------------------------
# CntbProvider argv + env + parsing
# ---------------------------------------------------------------------------

_PROVIDER_ENV = {
    "client_id": "cli-id",
    "client_secret": "clisecret",
    "username": "apiuser",
    "password": "apipw",
    "instance_id": "123456",
}


def _provider(responder: Responder, runner_box: list[FakeRunner]) -> CntbProvider:
    fake = FakeRunner(responder)
    runner_box.append(fake)
    return CntbProvider(binary="/usr/local/bin/cntb", runner=fake, **_PROVIDER_ENV)


def _snapshots_json() -> str:
    return json.dumps(
        [
            {"snapshotId": "a", "name": "dw-a", "createdDate": "2026-06-14T10:00:00Z"},
            {"id": "b", "name": "dw-b", "createdAt": "2026-06-10T09:00:00+00:00"},
            {"uuid": "c", "name": "dw-c", "created_date": "2026-06-01T00:00:00Z"},
        ]
    )


def test_provider_list_argv_env_and_lenient_parse() -> None:
    box: list[FakeRunner] = []
    provider = _provider(lambda argv, i: (0, _snapshots_json(), ""), box)
    rows = provider.list_snapshots()
    fake = box[0]
    assert fake.calls == [["/usr/local/bin/cntb", "-o", "json", "get", "snapshots", "123456"]]
    env = fake.envs[0]
    assert env is not None
    assert env[CNTB_ENV_CLIENT_ID] == "cli-id"
    assert env[CNTB_ENV_CLIENT_SECRET] == "clisecret"
    assert env[CNTB_ENV_USER] == "apiuser"
    assert env[CNTB_ENV_PASSWORD] == "apipw"
    assert env["CNTB_OAUTH2_CLIENTID"] == "cli-id"  # underscore alias rides along
    assert [row.id for row in rows] == ["a", "b", "c"]  # newest first
    assert rows[0].created_at == datetime(2026, 6, 14, 10, 0, tzinfo=timezone.utc)


def test_provider_list_accepts_data_envelope_and_skips_bad_rows() -> None:
    payload = json.dumps(
        {
            "data": [
                {"snapshotId": "good", "name": "g", "createdDate": "2026-06-14T00:00:00Z"},
                {"snapshotId": "no-date", "name": "x"},
                {"name": "no-id", "createdDate": "2026-06-14T00:00:00Z"},
                "junk",
                {"snapshotId": "bad-date", "name": "y", "createdDate": "yesterday-ish"},
                None,
            ]
        }
    )
    box: list[FakeRunner] = []
    provider = _provider(lambda argv, i: (0, payload, ""), box)
    rows = provider.list_snapshots()
    assert [row.id for row in rows] == ["good"]


def test_provider_list_garbage_stdout_is_empty_pass() -> None:
    box: list[FakeRunner] = []
    provider = _provider(lambda argv, i: (0, "not json at all", ""), box)
    assert provider.list_snapshots() == ()


def test_provider_create_argv_plain_id_and_garbage() -> None:
    box: list[FakeRunner] = []
    provider = _provider(lambda argv, i: (0, " 550e8400-e29b-41d4-a716-446655440000 \n", ""), box)
    new_id = provider.create_snapshot(name="dw-2026-06-15", description="d")
    assert new_id == "550e8400-e29b-41d4-a716-446655440000"
    assert box[0].calls == [
        [
            "/usr/local/bin/cntb",
            "-o",
            "json",
            "create",
            "snapshot",
            "123456",
            "--name",
            "dw-2026-06-15",
            "--description",
            "d",
        ]
    ]

    box2: list[FakeRunner] = []
    chatty = _provider(lambda argv, i: (0, "Snapshot created successfully", ""), box2)
    assert chatty.create_snapshot(name="n", description="d") == ""

    box3: list[FakeRunner] = []
    jsonny = _provider(
        lambda argv, i: (0, json.dumps({"data": [{"snapshotId": "sid-9"}]}), ""), box3
    )
    assert jsonny.create_snapshot(name="n", description="d") == "sid-9"


def test_provider_delete_argv() -> None:
    box: list[FakeRunner] = []
    provider = _provider(lambda argv, i: (0, "Snapshot deleted\n", ""), box)
    provider.delete_snapshot("snap-1")
    assert box[0].calls == [
        ["/usr/local/bin/cntb", "-o", "json", "delete", "snapshot", "123456", "snap-1"]
    ]


def test_provider_error_scrubs_secrets_and_keeps_stderr_tail() -> None:
    def responder(argv: list[str], i: int) -> tuple[int, str, str]:
        return 1, "", "401 Unauthorized: clientid=cli-id password=apipw secret=clisecret"

    box: list[FakeRunner] = []
    provider = _provider(responder, box)
    with pytest.raises(SnapshotProviderError) as excinfo:
        provider.list_snapshots()
    message = str(excinfo.value)
    for secret in ("cli-id", "apipw", "clisecret", "apiuser"):
        assert secret not in message
    assert "401 Unauthorized" in message
    assert "<redacted>" in message


def test_provider_missing_binary_raises_provider_error() -> None:
    def boom(argv: list[str], i: int) -> tuple[int, str, str]:
        raise OSError("No such file or directory")

    provider = CntbProvider(binary="/usr/local/bin/cntb", runner=FakeRunner(boom), **_PROVIDER_ENV)
    with pytest.raises(SnapshotProviderError, match="is /usr/local/bin/cntb installed"):
        provider.list_snapshots()


# ---------------------------------------------------------------------------
# install_cntb
# ---------------------------------------------------------------------------


def _make_tarball(tmp_path: Path) -> bytes:
    tarball = tmp_path / "release.tar.gz"
    payload = tmp_path / "cntb"
    payload.write_text("#!/bin/sh\necho cntb v1.7\n", encoding="utf-8")
    license_file = tmp_path / "LICENSE"
    license_file.write_text("GPL-3.0\n", encoding="utf-8")
    with tarfile.open(tarball, "w:gz") as tf:
        tf.add(payload, arcname="cntb")
        tf.add(license_file, arcname="LICENSE.md")
    return tarball.read_bytes()


def _install_runner(tmp_path: Path, blob: bytes) -> tuple[FakeRunner, dict[str, bytes]]:
    written: dict[str, bytes] = {}

    def responder(argv: list[str], i: int) -> tuple[int, str, str]:
        if argv[0] == "curl":
            out_path = argv[argv.index("--output") + 1]
            Path(out_path).write_bytes(blob)
            return 0, "", ""
        return 0, "", ""

    return FakeRunner(responder), written


def test_install_cntb_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "bin" / "cntb"
    monkeypatch.setattr(contabo, "CNTB_PATH", str(target))
    blob = _make_tarball(tmp_path)
    monkeypatch.setattr(contabo, "CNTB_SHA256_LINUX_AMD64", hashlib.sha256(blob).hexdigest())
    fake, _ = _install_runner(tmp_path, blob)

    installed, receipt = install_cntb(runner=fake)

    assert installed is True
    assert "installed" in receipt and "sha256 verified" in receipt
    kinds = [argv[0] for argv in fake.calls]
    assert kinds == ["curl", "tar", "install"]
    assert fake.calls[0][1:3] == ["-fsSL", "--output"]
    assert fake.calls[0][4] == contabo.CNTB_URL
    assert fake.calls[1][:2] == ["tar", "-xzf"]
    assert fake.calls[2][:3] == ["install", "-m", "0755"]
    assert Path(fake.calls[2][3]).name == "cntb"
    assert fake.calls[2][4] == str(target)


def test_install_cntb_checksum_mismatch_fails_before_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "bin" / "cntb"
    monkeypatch.setattr(contabo, "CNTB_PATH", str(target))
    blob = _make_tarball(tmp_path)
    monkeypatch.setattr(contabo, "CNTB_SHA256_LINUX_AMD64", "0" * 64)
    fake, _ = _install_runner(tmp_path, blob)

    installed, receipt = install_cntb(runner=fake)

    assert installed is False
    assert hashlib.sha256(blob).hexdigest() in receipt
    assert "0" * 64 in receipt
    # Verified BEFORE extracting: no tar and no install ever ran.
    assert [argv[0] for argv in fake.calls] == ["curl"]


def test_install_cntb_skips_when_version_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "cntb"
    target.write_text("existing", encoding="utf-8")
    monkeypatch.setattr(contabo, "CNTB_PATH", str(target))

    def responder(argv: list[str], i: int) -> tuple[int, str, str]:
        assert argv[0] == str(target) and argv[1] == "version"
        return 0, "cntb v1.7\n", ""

    fake = FakeRunner(responder)
    installed, receipt = install_cntb(runner=fake)
    assert installed is True
    assert "already present" in receipt
    assert fake.calls == [[str(target), "version"]]


def test_install_cntb_download_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contabo, "CNTB_PATH", str(tmp_path / "bin" / "cntb"))

    def responder(argv: list[str], i: int) -> tuple[int, str, str]:
        return 22, "", "curl: (22) The requested URL returned error: 404"

    installed, receipt = install_cntb(runner=FakeRunner(responder))
    assert installed is False
    assert "download failed" in receipt and "404" in receipt


# ---------------------------------------------------------------------------
# run_snapshot_pass
# ---------------------------------------------------------------------------


class FakeProvider:
    """Scripted provider: pops canned list results, counts create attempts."""

    def __init__(
        self,
        lists: list[tuple[SnapshotInfo, ...]],
        *,
        create_fails: int = 0,
        create_id: str = "snap-new",
    ) -> None:
        self._lists = lists
        self._create_fails = create_fails
        self._create_id = create_id
        self.calls: list[str] = []

    def list_snapshots(self) -> tuple[SnapshotInfo, ...]:
        self.calls.append("list")
        if len(self._lists) > 1:
            return self._lists.pop(0)
        return self._lists[0]

    def create_snapshot(self, *, name: str, description: str) -> str:
        self.calls.append(f"create:{name}")
        if self._create_fails:
            self._create_fails -= 1
            raise SnapshotProviderError("snapshot quota exceeded")
        return self._create_id

    def delete_snapshot(self, snapshot_id: str) -> None:
        self.calls.append(f"delete:{snapshot_id}")


def test_snapshot_pass_deletes_before_create_and_enforces_shape() -> None:
    before = (
        _snap("s1", 1),
        _snap("s2", 2),
        _snap("s3", 3),
        _snap("s8", 8),
        _snap("s15", 15),
        _snap("s20", 20),
    )
    after = (_snap("new", 0), *before[:5])
    provider = FakeProvider([before, after])

    receipt = run_snapshot_pass(provider, now=NOW)

    assert isinstance(receipt, SnapshotPassReceipt)
    assert receipt.created == "snap-new"
    # s20 goes in the pre-create prune; the post-create enforce pass then
    # evicts s3, because the fresh snapshot takes the newest daily slot.
    assert receipt.deleted == ("s20", "s3")
    # The quota-making delete precedes the create (delete-first); the only
    # later delete is the post-create shape-enforce eviction of s3.
    create_index = next(i for i, call in enumerate(provider.calls) if call.startswith("create:"))
    assert "delete:s20" in provider.calls[:create_index]
    assert provider.calls[create_index + 2] == "delete:s3"  # after the post-create re-list
    assert set(receipt.kept) == {"new", "s1", "s2", "s8", "s15"}
    assert provider.calls.count("create:dw-2026-06-15") == 1


def test_snapshot_pass_retries_create_once_after_second_prune() -> None:
    dailies = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3), _snap("s9", 9))
    provider = FakeProvider([dailies, dailies, (_snap("new", 0), *dailies)], create_fails=1)

    receipt = run_snapshot_pass(provider, now=NOW)

    assert len([c for c in provider.calls if c.startswith("create:")]) == 2
    assert receipt.created == "snap-new"
    assert any("retrying create" in note for note in receipt.notes)


def test_snapshot_pass_never_deletes_newest_snapshot() -> None:
    only = (_snap("s-new", 1), _snap("s-old", 2))
    provider = FakeProvider([only, (_snap("s-new", 1),)])

    receipt = run_snapshot_pass(provider, now=NOW, daily_keep=0, weekly_anchor_days=())

    assert "delete:s-new" not in provider.calls
    assert "delete:s-old" in provider.calls
    assert receipt.deleted == ("s-old",)
    assert any("prune guard" in note for note in receipt.notes)
    assert receipt.created == "snap-new"


def test_snapshot_pass_create_fails_twice_reports_without_retry_loop() -> None:
    dailies = (_snap("s1", 1), _snap("s2", 2), _snap("s3", 3))
    provider = FakeProvider([dailies, dailies, dailies], create_fails=2)

    receipt = run_snapshot_pass(provider, now=NOW)

    assert receipt.created is None
    assert [c for c in provider.calls if c.startswith("create:")] == [
        "create:dw-2026-06-15",
        "create:dw-2026-06-15",
    ]
    assert any("create failed" in note for note in receipt.notes)
    assert any("create retry failed" in note for note in receipt.notes)


# ---------------------------------------------------------------------------
# render_snapshot_units
# ---------------------------------------------------------------------------


def test_render_snapshot_units_shape() -> None:
    service, timer = render_snapshot_units(
        env_file=Path("/root/dokploy-wizard/.install.env"),
        state_dir=Path("/root/dokploy-wizard/.dokploy-wizard-state"),
        repo_src=Path("/root/dokploy-wizard/src"),
    )
    assert "ConditionPathExists=/root/dokploy-wizard/.install.env" in service
    assert (
        "ExecStart=/usr/bin/python3 -m dokploy_wizard snapshot --automatic "
        "--env-file /root/dokploy-wizard/.install.env "
        "--state-dir /root/dokploy-wizard/.dokploy-wizard-state" in service
    )
    assert "Environment=PYTHONPATH=/root/dokploy-wizard/src" in service
    assert "Type=oneshot" in service
    assert "Nice=10" in service
    assert "OnBootSec=10min" in timer
    assert "OnUnitActiveSec=24h" in timer
    assert "AccuracySec=5min" in timer
    assert "WantedBy=timers.target" in timer


# -- CLI verbs (ADR 0034 operator + timer surface) -----------------------------


ENV_KEYS = {
    "SNAPSHOT_PROVIDER": "contabo",
    "CONTABO_API_CLIENT_ID": "cid",
    "CONTABO_API_CLIENT_SECRET": "csecret",
    "CONTABO_API_USERNAME": "user",
    "CONTABO_API_PASSWORD": "pw",
    "CONTABO_INSTANCE_ID": "42",
}


def _env_file(tmp_path: Path, values: dict[str, str]) -> Path:
    path = tmp_path / "snap.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def _snapshot_args(
    tmp_path: Path, verb: str, values: dict[str, str]
) -> argparse.Namespace:
    from dokploy_wizard.cli import build_parser

    env = _env_file(tmp_path, values)
    return build_parser().parse_args(
        ["snapshot", "--env-file", str(env), "--state-dir", str(tmp_path / "state"), verb]
    )


def test_cli_snapshot_status_lists_roster_and_prune_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dokploy_wizard import cli, snapshots

    provider = FakeProvider([tuple([_snap(f"s{day}", day) for day in (1, 2, 3, 9, 20)])])
    monkeypatch.setattr(snapshots, "resolve_provider", lambda values: provider)

    rc = cli._handle_snapshot(_snapshot_args(tmp_path, "--status", ENV_KEYS))
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["count"] == 5
    assert len(payload["snapshots"]) == 5


def test_cli_snapshot_now_runs_pass_and_installs_cntb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dokploy_wizard import cli, snapshots

    provider = FakeProvider([tuple([_snap(f"s{day}", day) for day in (1, 2, 3, 8, 15)])])
    monkeypatch.setattr(snapshots, "resolve_provider", lambda values: provider)
    monkeypatch.setattr(snapshots, "install_cntb", lambda **_kw: (True, "fake installed"))

    args = _snapshot_args(tmp_path, "--now", ENV_KEYS)
    monkeypatch.setattr("dokploy_wizard.cli.os.geteuid", lambda: 0)
    rc = cli._handle_snapshot(args)
    capsys.readouterr()
    assert rc == 0
    assert any(call.startswith("create:dw-") for call in provider.calls)


def test_cli_snapshot_automatic_is_silent_zero_when_lane_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dokploy_wizard.cli import _handle_snapshot

    values = {
        k: v
        for k, v in ENV_KEYS.items()
        if k != "SNAPSHOT_PROVIDER" and not k.startswith("CONTABO_")
    }
    values["ROOT_DOMAIN"] = "example.com"  # unrelated keys never light the lane
    rc = _handle_snapshot(_snapshot_args(tmp_path, "--automatic", values))
    assert rc == 0
    out = capsys.readouterr().out
    assert "lane off" in out and "no provider signal" in out


def test_cli_snapshot_automatic_off_message_names_the_brake(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dokploy_wizard.cli import _handle_snapshot

    # The opt-out brake is honored even next to full credentials (ADR 0034).
    values = dict(ENV_KEYS, SNAPSHOT_AUTO_BACKUP="false")
    rc = _handle_snapshot(_snapshot_args(tmp_path, "--automatic", values))
    assert rc == 0
    assert "SNAPSHOT_AUTO_BACKUP is explicitly off" in capsys.readouterr().out


def test_cli_snapshot_misconfigured_provider_fails_early(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dokploy_wizard.cli import _handle_snapshot

    values = dict(ENV_KEYS, CONTABO_API_PASSWORD="")
    rc = _handle_snapshot(_snapshot_args(tmp_path, "--status", values))
    assert rc == 2
    assert "CONTABO_API_PASSWORD" in capsys.readouterr().out


# -- ADR 0034: quota-adaptive shape + auto-backup default --------------------

_FULL_CONTABO = {
    "CONTABO_API_CLIENT_ID": "cid",
    "CONTABO_API_CLIENT_SECRET": "secret",
    "CONTABO_API_USERNAME": "user@example.invalid",
    "CONTABO_API_PASSWORD": "pw",
    "CONTABO_INSTANCE_ID": "42",
}


def _snapshots(count: int, *, start_age_days: int = 1) -> tuple[SnapshotInfo, ...]:
    return tuple(
        _snap(f"cap{i}", start_age_days + i) for i in range(count)
    )


def test_plan_pruning_hard_cap_demotes_oversized_shape() -> None:
    """A stale 5-slot shape against a measured 2-slot plan keeps the newest 2."""
    snaps = (
        _snap("s1", 1), _snap("s2", 2), _snap("s3", 3),
        _snap("s8", 8), _snap("s15", 15), _snap("s20", 20),
    )
    plan = plan_pruning(snaps, now=NOW, max_snapshots=2)
    assert [s.id for s in plan.keep] == ["s1", "s2"]
    assert {s.id for s in plan.delete} == {"s3", "s8", "s15", "s20"}


def test_derive_shape_matrix() -> None:
    assert derive_shape(None) == (3, (7, 14))
    assert derive_shape(5) == (3, (7, 14))
    assert derive_shape(4) == (3, (7,))
    assert derive_shape(3) == (3, ())
    assert derive_shape(2) == (2, ())
    assert derive_shape(1) == (1, ())


def test_parse_snapshot_cap_reads_the_measured_402_message() -> None:
    measured = (
        'cntb create snapshot failed (rc=1): {"message":"Total snapshots exceed '
        'the total max limit of 2 snapshots","statusCode":402}'
    )
    assert parse_snapshot_cap(measured) == 2
    assert parse_snapshot_cap("snapshot quota exceeded") is None


class _QuotaCapProvider:
    """Create fails once with the box-measured Contabo 402 body."""

    def __init__(self, lists: list[tuple[SnapshotInfo, ...]]) -> None:
        self._lists = lists
        self.calls: list[str] = []
        self._fail_once = True

    def list_snapshots(self) -> tuple[SnapshotInfo, ...]:
        self.calls.append("list")
        if len(self._lists) > 1:
            return self._lists.pop(0)
        return self._lists[0]

    def create_snapshot(self, *, name: str, description: str) -> str:
        self.calls.append(f"create:{name}")
        if self._fail_once:
            self._fail_once = False
            raise SnapshotProviderError(
                'cntb create snapshot failed (rc=1): {"message":"Total snapshots '
                'exceed the total max limit of 2 snapshots","statusCode":402}'
            )
        return "snap-new"

    def delete_snapshot(self, snapshot_id: str) -> None:
        self.calls.append(f"delete:{snapshot_id}")


def test_pass_learns_the_slot_cap_persists_it_and_converges(tmp_path: Path) -> None:
    """The measured V95 night: 2 rows on the box, the create 402s at "limit
    of 2", and the SAME pass adapts — persist, re-tune, free a slot, retry."""
    store = tmp_path / QUOTA_STORE_FILENAME
    before = (_snap("s1", 0), _snap("s2", 1))
    # Second list: s2 is still on the box — the re-tuned retry prune is what
    # must free the slot before the create can land.
    provider = _QuotaCapProvider([before, before, (_snap("new", 0), _snap("s1", 1))])

    receipt = run_snapshot_pass(provider, now=NOW, quota_path=store)

    assert receipt.created == "snap-new"
    assert "delete:s2" in provider.calls
    create_calls = [i for i, c in enumerate(provider.calls) if c.startswith("create:")]
    assert len(create_calls) == 2
    assert "delete:s2" in provider.calls[create_calls[0]:create_calls[1]]
    assert any("learned the provider slot cap (2)" in note for note in receipt.notes)
    assert read_max_snapshots(store) == 2


def test_pass_honors_a_persisted_cap_without_the_error_round_trip(tmp_path: Path) -> None:
    """Once the cap is known the pre-create prune reserves the slot up front."""
    store = tmp_path / QUOTA_STORE_FILENAME
    write_max_snapshots(store, 2)
    before = (_snap("s1", 0), _snap("s2", 1))
    provider = _QuotaCapProvider([before, before, (_snap("new", 0), _snap("s1", 1))])
    provider._fail_once = False  # with the cap known, the create never 402s

    receipt = run_snapshot_pass(provider, now=NOW, quota_path=store)

    assert receipt.created == "snap-new"
    assert provider.calls.index("delete:s2") < next(
        i for i, c in enumerate(provider.calls) if c.startswith("create:")
    )
    assert not any("learned" in note for note in receipt.notes)


# -- ADR 0034: auto-backup inference matrix -----------------------------------

def test_resolve_provider_infers_contabo_from_credentials_alone() -> None:
    provider = resolve_provider(dict(_FULL_CONTABO))
    assert provider is not None
    assert isinstance(provider, contabo.CntbProvider)


def test_resolve_provider_infers_contabo_from_the_host_signature() -> None:
    values = {"HOST_HOSTNAME": "vmi200000001.contaboserver.net", **_FULL_CONTABO}
    assert resolve_provider(values) is not None
    # Signature without the credential set is loud, not silent.
    with pytest.raises(ValueError, match="CONTABO_API_CLIENT_SECRET"):
        resolve_provider({"HOST_HOSTNAME": "vmi200000001.contaboserver.net"})


def test_resolve_provider_auto_backup_opt_out_beats_explicit_provider() -> None:
    values = {"SNAPSHOT_PROVIDER": "contabo", "SNAPSHOT_AUTO_BACKUP": "false", **_FULL_CONTABO}
    assert resolve_provider(values) is None


def test_resolve_provider_no_signal_stays_dark() -> None:
    assert resolve_provider({"ROOT_DOMAIN": "example.com"}) is None


def test_env_max_slots_parses_and_rejects_garbage() -> None:
    assert env_max_slots({"SNAPSHOT_MAX_SLOTS": "2"}) == 2
    assert env_max_slots({"SNAPSHOT_MAX_SLOTS": "0"}) is None
    assert env_max_slots({"SNAPSHOT_MAX_SLOTS": "wide"}) is None
    assert env_max_slots({}) is None


# -- ADR 0034: instance auto-discovery (CONTABO_INSTANCE_ID is optional) ------

_INSTANCES_JSON = (
    "["
    '{"instanceId": 203712111, "name": "vmi3712111",'
    '"ipConfig": {"v4": {"ip": "157.173.124.231"}}, "additionalIps": []},'
    '{"instanceId": 200000001, "name": "vmi200000001",'
    '"ipConfig": {"v4": {"ip": "203.0.113.23"}}, "additionalIps": []}'
    "]"
)


class _DiscoveryRunner(FakeRunner):
    def __init__(self, instances_json: str = _INSTANCES_JSON) -> None:
        super().__init__(_ok)
        self._instances_json = instances_json

    def __call__(
        self,
        argv: object,
        *,
        capture_output: bool = False,
        text: bool = False,
        env: dict[str, str] | None = None,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        result = super().__call__(
            argv, capture_output=capture_output, text=text, env=env, **kwargs
        )
        argv_list = [str(part) for part in argv]  # type: ignore[attr-defined]
        if argv_list[-2:] == ["get", "instances"]:
            result.stdout = self._instances_json
        return result


def _discovery_provider(
    runner: _DiscoveryRunner, *, vps_ip: str = "203.0.113.23", instance_id: str = ""
) -> CntbProvider:
    return CntbProvider(
        binary="/usr/local/bin/cntb",
        runner=runner,
        client_id="cid",
        client_secret="csecret",
        username="user",
        password="pw",
        instance_id=instance_id,
        vps_ip=vps_ip,
    )


def test_provider_discovers_the_instance_by_box_ip() -> None:
    """The reference box: two instances on the account — the IP match picks ours."""
    runner = _DiscoveryRunner()
    provider = _discovery_provider(runner)
    provider.list_snapshots()
    assert ["/usr/local/bin/cntb", "-o", "json", "get", "instances"] == runner.calls[0]
    assert ["/usr/local/bin/cntb", "-o", "json", "get", "snapshots", "200000001"] == runner.calls[1]


def test_provider_discovers_via_additional_ip_and_caches() -> None:
    rows = (
        '[{"instanceId": 42, "name": "extra",'
        '"ipConfig": {"v4": {"ip": "1.2.3.4"}},'
        '"additionalIps": [{"ip": "203.0.113.23"}]}]'
    )
    runner = _DiscoveryRunner(rows)
    provider = _discovery_provider(runner)
    provider.list_snapshots()
    provider.list_snapshots()
    assert sum(1 for call in runner.calls if call[-2:] == ["get", "instances"]) == 1


def test_provider_explicit_instance_skips_discovery() -> None:
    runner = _DiscoveryRunner()
    _discovery_provider(runner, instance_id="200000001").list_snapshots()
    assert all(call[-2:] != ["get", "instances"] for call in runner.calls)


def test_provider_no_ip_match_names_the_inventory() -> None:
    provider = _discovery_provider(_DiscoveryRunner(), vps_ip="9.9.9.9")
    try:
        provider.list_snapshots()
        raise AssertionError("expected SnapshotProviderError")
    except SnapshotProviderError as exc:
        assert "no Contabo instance carries VPS_HOST 9.9.9.9" in str(exc)
        assert "203712111" in str(exc)  # the honest inventory in the message


def test_provider_ambiguous_ips_raise_not_guess() -> None:
    rows = (
        '[{"instanceId": 1, "name": "a", "ipConfig": {"v4": {"ip": "9.9.9.9"}},'
        '"additionalIps": []},'
        '{"instanceId": 2, "name": "b", "ipConfig": {"v4": {"ip": "9.9.9.9"}},'
        '"additionalIps": []}]'
    )
    provider = _discovery_provider(_DiscoveryRunner(rows), vps_ip="9.9.9.9")
    try:
        provider.list_snapshots()
        raise AssertionError("expected SnapshotProviderError")
    except SnapshotProviderError as exc:
        assert "disambiguate" in str(exc)


def test_provider_without_vps_host_or_instance_is_loud() -> None:
    provider = _discovery_provider(_DiscoveryRunner(), vps_ip="")
    try:
        provider.list_snapshots()
        raise AssertionError("expected SnapshotProviderError")
    except SnapshotProviderError as exc:
        assert "VPS_HOST is unset" in str(exc)


def test_resolve_provider_builds_without_the_instance_key() -> None:
    four_keys = {k: v for k, v in _FULL_CONTABO.items() if k != "CONTABO_INSTANCE_ID"}
    four_keys["VPS_HOST"] = "203.0.113.23"
    provider = resolve_provider(four_keys)
    assert isinstance(provider, contabo.CntbProvider)
    assert provider._instance_id == ""  # lazy: discovered on first call
    blanked = dict(_FULL_CONTABO, CONTABO_INSTANCE_ID="   ")
    assert resolve_provider(blanked) is not None  # a blank pin is simply no pin


def test_resolve_provider_instance_key_alone_still_needs_the_credentials() -> None:
    with pytest.raises(ValueError, match="CONTABO_API_CLIENT_ID"):
        resolve_provider({"CONTABO_INSTANCE_ID": "42"})
