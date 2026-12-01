"""Behavioral tests for scripts/healthcheck.py (ENG-009, AUDIT_COWORK_20261023).

Loaded via importlib like tests/unit/test_evidence_status.py does for
scripts/evidence_status.py.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from scripts import healthcheck as module
else:
    spec = importlib.util.spec_from_file_location(
        "healthcheck", Path(__file__).resolve().parents[2] / "scripts" / "healthcheck.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)


def test_pause_retry_matches_the_scheduler_floor() -> None:
    """rts6 low: healthcheck hard-codes this value, so bind it to its source."""
    spec = importlib.util.spec_from_file_location(
        "think_schedule_for_healthcheck",
        Path(__file__).resolve().parents[2] / "packaging" / "think_schedule.py",
    )
    assert spec is not None and spec.loader is not None
    schedule = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = schedule
    spec.loader.exec_module(schedule)
    assert module.PAUSE_RETRY_SECONDS == schedule.MIN_MINUTES * 60


def _write_mind_db(path: Path, *, model_response_at: datetime | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE entries (seq INTEGER PRIMARY KEY, category TEXT, created_at TEXT)"
        )
        if model_response_at is not None:
            connection.execute(
                "INSERT INTO entries(category, created_at) VALUES ('model_response', ?)",
                (model_response_at.isoformat(),),
            )
        connection.commit()
    finally:
        connection.close()


def _write_heartbeat(
    path: Path,
    *,
    status: str = "healthy",
    age_s: float = 5.0,
    failing_stages: dict[str, Any] | None = None,
    think_schedule: dict[str, Any] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "status": status,
        "cognition": {"status": "healthy"},
        "failing_stages": failing_stages or {},
        "pid": 1234,
        "wall_time": time.time() - age_s,
        "ticks": 1,
        "phase": "idle",
        "timeline_id": "t",
    }
    if think_schedule is not None:
        payload["think_schedule"] = think_schedule
    path.write_text(json.dumps(payload))


class TestHeartbeatInfo:
    def test_missing_file_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "nope" / "daemon.heartbeat")
        assert module.heartbeat_info() is None

    def test_reads_real_daemon_heartbeat_shape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ENG-009: the daemon writes <data-root>/daemon.heartbeat, not
        # loop-data/heartbeat.json -- this is the exact field shape
        # jarvis_daemon.Daemon._write_heartbeat_throttled produces.
        heartbeat = tmp_path / "daemon.heartbeat"
        _write_heartbeat(heartbeat, status="degraded", age_s=12, failing_stages={"contact": {}})
        monkeypatch.setattr(module, "HEARTBEAT", heartbeat)
        info = module.heartbeat_info()
        assert info is not None
        assert info["status"] == "degraded"
        assert info["failing_stages"] == {"contact": {}}
        assert 11 <= info["age_s"] <= 13

    def test_corrupt_json_is_none_not_a_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        heartbeat = tmp_path / "daemon.heartbeat"
        heartbeat.write_text("{not json")
        monkeypatch.setattr(module, "HEARTBEAT", heartbeat)
        assert module.heartbeat_info() is None


class TestRecentHello:
    def test_local_time_log_line_within_window_is_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ENG-009: the gateway's RotatingFileHandler formats %(asctime)s in
        # *local* time (logging.Formatter's default), so a line written "now"
        # must be recognized as "now" regardless of the host's UTC offset.
        # The old code attached tzinfo=UTC to a local-time string and shifted
        # every comparison by the local offset (8h under CST) -- this test
        # fails under that bug on any host not already in UTC.
        log = tmp_path / "voice-gateway.log"
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log.write_text(f"{now_local} INFO hello device=iphone device_type=phone\n")
        monkeypatch.setattr(module, "GATEWAY_LOG", log)
        assert module.recent_hello(30) is True

    def test_local_time_log_line_outside_window_is_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = tmp_path / "voice-gateway.log"
        stale = (datetime.now() - timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")
        log.write_text(f"{stale} INFO hello device=iphone device_type=phone\n")
        monkeypatch.setattr(module, "GATEWAY_LOG", log)
        assert module.recent_hello(30) is False

    def test_missing_log_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
        assert module.recent_hello(30) is None


class TestCognitionAge:
    def test_fresh_model_response_is_small(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "mind.db"
        _write_mind_db(db, model_response_at=datetime.now(UTC) - timedelta(seconds=5))
        monkeypatch.setattr(module, "MIND_DB", db)
        age = module.cognition_age()
        assert age is not None
        assert 4 <= age <= 10

    def test_stale_model_response_is_large(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "mind.db"
        _write_mind_db(db, model_response_at=datetime.now(UTC) - timedelta(hours=2))
        monkeypatch.setattr(module, "MIND_DB", db)
        age = module.cognition_age()
        assert age is not None
        assert age > module.MAX_COGNITION_AGE_S

    def test_no_model_response_row_is_none_not_a_false_alarm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "mind.db"
        _write_mind_db(db, model_response_at=None)
        monkeypatch.setattr(module, "MIND_DB", db)
        assert module.cognition_age() is None

    def test_missing_db_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(module, "MIND_DB", tmp_path / "absent.db")
        assert module.cognition_age() is None


class TestVendorIntegrity:
    def test_matching_counts_report_match_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendor = tmp_path / "upstream"
        vendor.mkdir()
        (vendor / "a.py").write_text("x")
        (vendor / "b.py").write_text("y")
        manifest = tmp_path / "VENDOR_MANIFEST.json"
        manifest.write_text(json.dumps({"file_count": 2}))
        monkeypatch.setattr(module, "VENDOR_DIR", vendor)
        monkeypatch.setattr(module, "VENDOR_MANIFEST", manifest)
        result = module.vendor_integrity()
        assert result == {"expected_file_count": 2, "actual_file_count": 2, "match": True}

    def test_extra_noise_file_reports_mismatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendor = tmp_path / "upstream"
        vendor.mkdir()
        (vendor / "a.py").write_text("x")
        (vendor / ".DS_Store").write_text("junk")
        manifest = tmp_path / "VENDOR_MANIFEST.json"
        manifest.write_text(json.dumps({"file_count": 1}))
        monkeypatch.setattr(module, "VENDOR_DIR", vendor)
        monkeypatch.setattr(module, "VENDOR_MANIFEST", manifest)
        result = module.vendor_integrity()
        assert result is not None
        assert result["match"] is False
        assert result["actual_file_count"] == 2

    def test_missing_manifest_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendor = tmp_path / "upstream"
        vendor.mkdir()
        monkeypatch.setattr(module, "VENDOR_DIR", vendor)
        monkeypatch.setattr(module, "VENDOR_MANIFEST", tmp_path / "absent.json")
        assert module.vendor_integrity() is None


class TestBackupStatus:
    def test_fresh_ok_backup_reports_small_age(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "latest.json").write_text(
            json.dumps({"created_at": datetime.now(UTC).isoformat(), "ok": True, "path": "x"})
        )
        monkeypatch.setattr(module, "BACKUP_DIR", backups)
        status = module.backup_status()
        assert status is not None
        assert status["ok"] is True
        assert status["age_hours"] < 1

    def test_stale_backup_reports_large_age(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backups = tmp_path / "backups"
        backups.mkdir()
        old = datetime.now(UTC) - timedelta(hours=72)
        (backups / "latest.json").write_text(
            json.dumps({"created_at": old.isoformat(), "ok": True, "path": "x"})
        )
        monkeypatch.setattr(module, "BACKUP_DIR", backups)
        status = module.backup_status()
        assert status is not None
        assert status["age_hours"] > module.MAX_BACKUP_AGE_H

    def test_missing_latest_json_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "absent")
        assert module.backup_status() is None


class TestCheckIntegration:
    def test_healthy_system_reports_no_problems_from_the_new_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "daemon.heartbeat")
        _write_heartbeat(module.HEARTBEAT, status="healthy", age_s=1)
        monkeypatch.setattr(module, "MIND_DB", tmp_path / "mind.db")
        _write_mind_db(module.MIND_DB, model_response_at=datetime.now(UTC) - timedelta(seconds=1))
        monkeypatch.setattr(module, "VENDOR_DIR", tmp_path / "absent-vendor")
        monkeypatch.setattr(module, "VENDOR_MANIFEST", tmp_path / "absent-manifest.json")
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "latest.json").write_text(
            json.dumps({"created_at": datetime.now(UTC).isoformat(), "ok": True, "path": "x"})
        )
        monkeypatch.setattr(module, "BACKUP_DIR", backups)
        monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
        monkeypatch.setattr(module, "HOME", tmp_path)

        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert codes.isdisjoint(
            {
                "heartbeat_missing",
                "heartbeat_stale",
                "heartbeat_status",
                "heartbeat_failing_stages",
                "cognition_stall",
                "vendor_mismatch",
                "backup_missing",
                "backup_stale",
                "backup_failed",
            }
        )
        assert report["heartbeat"]["status"] == "healthy"

    def test_degraded_heartbeat_and_stale_cognition_are_both_flagged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "daemon.heartbeat")
        _write_heartbeat(
            module.HEARTBEAT, status="degraded", age_s=1, failing_stages={"contact": {}}
        )
        monkeypatch.setattr(module, "MIND_DB", tmp_path / "mind.db")
        _write_mind_db(module.MIND_DB, model_response_at=datetime.now(UTC) - timedelta(hours=3))
        monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
        monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "absent-backups")
        monkeypatch.setattr(module, "HOME", tmp_path)

        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "heartbeat_status" in codes
        assert "heartbeat_failing_stages" in codes
        assert "cognition_stall" in codes
        assert "backup_missing" in codes


class TestHeartbeatAgeThreshold:
    """(MAJOR, independent review 2026-10-24): MAX_HEARTBEAT_AGE_S must be
    derived from jarvis_daemon.py's own MODEL_BUDGET_SECONDS, not a round
    900 shorter than one legitimate slow model call. 2000s is still within
    budget (DAEMON_MODEL_BUDGET_SECONDS=2100 + DAEMON_IDLE_SECONDS=300 =
    2400); 2500s is past it.
    """

    @staticmethod
    def _setup_otherwise_clean(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, heartbeat_age_s: float
    ) -> None:
        monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "daemon.heartbeat")
        _write_heartbeat(module.HEARTBEAT, status="healthy", age_s=heartbeat_age_s)
        monkeypatch.setattr(module, "MIND_DB", tmp_path / "mind.db")
        _write_mind_db(module.MIND_DB, model_response_at=datetime.now(UTC) - timedelta(seconds=1))
        monkeypatch.setattr(module, "VENDOR_DIR", tmp_path / "absent-vendor")
        monkeypatch.setattr(module, "VENDOR_MANIFEST", tmp_path / "absent-manifest.json")
        backups = tmp_path / "backups"
        backups.mkdir()
        (backups / "latest.json").write_text(
            json.dumps({"created_at": datetime.now(UTC).isoformat(), "ok": True, "path": "x"})
        )
        monkeypatch.setattr(module, "BACKUP_DIR", backups)
        monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
        monkeypatch.setattr(module, "HOME", tmp_path)

    def test_2000s_is_within_the_model_budget_and_does_not_alarm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup_otherwise_clean(tmp_path, monkeypatch, heartbeat_age_s=2000)
        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "heartbeat_stale" not in codes

    def test_2500s_exceeds_the_model_budget_and_alarms(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup_otherwise_clean(tmp_path, monkeypatch, heartbeat_age_s=2500)
        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "heartbeat_stale" in codes


class TestAlertDedup:
    def test_first_call_alerts_second_call_within_window_does_not(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "alert-state"
        assert module.apply_dedup(state_dir, ["gateway_port"]) is True
        assert module.apply_dedup(state_dir, ["gateway_port"]) is False

    def test_different_problem_set_alerts_again(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "alert-state"
        assert module.apply_dedup(state_dir, ["gateway_port"]) is True
        assert module.apply_dedup(state_dir, ["backup_missing"]) is True

    def test_no_problems_never_alerts(self, tmp_path: Path) -> None:
        assert module.apply_dedup(tmp_path / "alert-state", []) is False

    def test_state_dir_is_private(self, tmp_path: Path) -> None:
        import stat

        state_dir = tmp_path / "alert-state"
        module.apply_dedup(state_dir, ["gateway_port"])
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        marker = state_dir / "last-problem.json"
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600

    def test_existing_looser_directory_owned_by_us_is_tightened_to_0700(
        self, tmp_path: Path
    ) -> None:
        import stat

        # (MINOR, independent review): a state dir left over from some other
        # install step at 0750/0755 must not stay that way just because
        # mkdir(exist_ok=True) silently ignores mode= on an existing path.
        state_dir = tmp_path / "alert-state"
        state_dir.mkdir(mode=0o755)
        module.apply_dedup(state_dir, ["gateway_port"])
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700

    def test_directory_owned_by_someone_else_is_refused_not_chmodded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state_dir = tmp_path / "alert-state"
        state_dir.mkdir(mode=0o700)
        real_uid = state_dir.stat().st_uid
        monkeypatch.setattr(module.os, "getuid", lambda: real_uid + 1)
        with pytest.raises(PermissionError):
            module.apply_dedup(state_dir, ["gateway_port"])


def test_main_exit_code_reflects_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(module, "HOME", tmp_path)
    monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "absent.heartbeat")
    monkeypatch.setattr(module, "MIND_DB", tmp_path / "absent.db")
    monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
    monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "absent-backups")
    monkeypatch.setattr(sys, "argv", ["healthcheck.py", "--json"])
    exit_code = module.main()
    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"]
    assert "heartbeat_missing" in payload["problem_codes"]


class TestThinkScheduleBranch:
    """Sir 2026-10-30: a scheduled wait is not "cognition stalled".

    With thinking spaced by JARVIS's own decision, age-since-last-round stopped
    being evidence of a fault. The schedule's own due time is.
    """

    @staticmethod
    def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: dict[str, Any] | None):
        monkeypatch.setattr(module, "HEARTBEAT", tmp_path / "daemon.heartbeat")
        _write_heartbeat(module.HEARTBEAT, status="healthy", age_s=1, think_schedule=schedule)
        monkeypatch.setattr(module, "MIND_DB", tmp_path / "mind.db")
        # A round three hours ago: a fault under the old rule, normal on a schedule.
        _write_mind_db(module.MIND_DB, model_response_at=datetime.now(UTC) - timedelta(hours=3))
        monkeypatch.setattr(module, "GATEWAY_LOG", tmp_path / "absent.log")
        monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "absent-backups")
        monkeypatch.setattr(module, "HOME", tmp_path)
        monkeypatch.setattr(module, "VENDOR_DIR", tmp_path / "absent-vendor")
        monkeypatch.setattr(module, "VENDOR_MANIFEST", tmp_path / "absent.json")

    def test_a_round_scheduled_hours_out_is_not_a_stall(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 3600.0,
                "next_due": now + 1800.0,
                "due_in_seconds": 1800.0,
                "overdue_seconds": 0.0,
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_stall" not in codes
        assert "cognition_overdue" not in codes
        assert report["think_schedule"]["mode"] == "on"

    def test_past_the_due_time_plus_one_model_budget_is_a_fault(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 3600.0,
                "next_due": now - 4000.0,
                "due_in_seconds": -4000.0,
                "overdue_seconds": 1900.0,
            },
        )
        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
        assert "cognition_stall" not in codes

    def test_a_deliberate_pause_is_reported_not_alarmed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rts2 medium: a planned pause says why; it is not a stalled round."""
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now + 600.0,
                "due_in_seconds": 600.0,
                # A heartbeat that still carries the owed round from before the
                # pause: 800 s of overdue -- past the alarm threshold, but still
                # inside the pause's own 600 s retry window plus one margin.
                "expected_due": now - 2900.0,
                "overdue_seconds": 800.0,
                "paused": True,
                "pause_reason": "cost_cap",
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" not in codes
        assert report["think_schedule"]["paused"] is True
        assert report["think_schedule"]["pause_exempt"] is True
        assert report["think_schedule"]["pause_reason"] == "cost_cap"

    def test_a_pause_older_than_its_retry_window_still_alarms(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rts3 medium: the exemption must expire; `paused` cannot hide a stall.

        The scheduler retries a paused round after MIN_MINUTES (10 min). A
        heartbeat that still says `paused` an hour past the owed time means the
        retry never happened, which is exactly the stuck round to page Sir for.
        """
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now - 7000.0,
                "due_in_seconds": -7000.0,
                "expected_due": now - 7200.0,
                "overdue_seconds": 7000.0,
                "paused": True,
                "pause_reason": "cost_cap",
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
        assert report["think_schedule"]["paused"] is True
        assert report["think_schedule"]["pause_exempt"] is False

    def test_a_busy_lane_is_reported_but_not_alarmed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rts4 medium: a yield (dialogue/chat/sense) is not a stalled round."""
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now + 60.0,
                "due_in_seconds": 60.0,
                # A yielded round keeps its owed time fresh, so the heartbeat
                # carries no overdue while the lane stays busy.
                "expected_due": now + 60.0,
                "overdue_seconds": 0.0,
                "yielded": True,
                "yield_reason": "dialogue_busy",
                "yield_seconds": 1500.0,
                "yield_expired": False,
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" not in codes
        assert report["think_schedule"]["yielded"] is True
        assert report["think_schedule"]["yield_reason"] == "dialogue_busy"

    def test_a_yield_past_its_bound_alarms_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rts4 medium: the yield exemption ends; silence is a stall again."""
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now + 600.0,
                "due_in_seconds": 600.0,
                # The chain outlived its bound: the schedule put the owed time
                # back where the chain began, so overdue is real again.
                "expected_due": now - 4000.0,
                "overdue_seconds": 1900.0,
                "yielded": True,
                "yield_reason": "dialogue_busy",
                "yield_seconds": 3900.0,
                "yield_expired": True,
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
        assert report["think_schedule"]["yield_expired"] is True

    def test_a_pause_does_not_hide_an_overdue_round_forever(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the explicit pause flag exempts; a missing one still alarms."""
        now = time.time()
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now - 4000.0,
                "due_in_seconds": -4000.0,
                "expected_due": now - 4000.0,
                "overdue_seconds": 3900.0,
                "paused": False,
                "pause_reason": None,
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
        assert report["think_schedule"]["paused"] is False

    def test_shadow_and_off_keep_the_old_fixed_age_rule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(tmp_path, monkeypatch, {"mode": "shadow", "next_due": time.time() + 60})
        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_stall" in codes

    def test_a_failing_round_alarms_even_while_next_due_looks_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """rts1 #4: a failed attempt pushes next_due; the owed round does not move."""
        now = time.time()
        overdue = 7200.0 - module.DAEMON_MODEL_BUDGET_SECONDS
        self._setup(
            tmp_path,
            monkeypatch,
            {
                "mode": "on",
                "interval_seconds": 1800.0,
                "next_due": now + 60.0,  # the retry is always "about to happen"
                "due_in_seconds": 60.0,
                "expected_due": now - 7200.0,  # the round actually owed is old
                "overdue_seconds": overdue,
            },
        )
        problems, report = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
        assert "cognition_stall" not in codes
        assert report["think_schedule"]["overdue_seconds"] >= overdue

    def test_the_reported_overdue_alone_is_enough(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An older heartbeat that only carries the daemon's own reading."""
        self._setup(
            tmp_path,
            monkeypatch,
            {"mode": "on", "next_due": time.time() + 60.0, "overdue_seconds": 4000.0},
        )
        problems, _ = module.check()
        codes = {code for code, _ in problems}
        assert "cognition_overdue" in codes
