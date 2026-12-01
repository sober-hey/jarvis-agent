"""工人 home 必须铺引擎配置：否则子进程必然 "Unknown provider"（实测 moa_exit_1）。

为什么这条要有测试：评审通道（DelegationReviewer）长期漏了 ``run()`` 里已有的铺配置步骤，
表现是车道评审永远起不来。这是「静默失效」——错误只在子进程 stderr 里，父进程只看得到退出码。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import delegation_lane as lane


def _source(tmp_path: Path, text: str = "providers: {jarvis-77api: {}}\n") -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_config_is_staged_into_worker_home(tmp_path):
    home = tmp_path / "hermes-home"
    staged = lane.stage_engine_config(home, _source(tmp_path))
    assert staged == home / "config.yaml"
    assert staged.read_text(encoding="utf-8").startswith("providers:")
    assert (staged.stat().st_mode & 0o777) == 0o600


def test_missing_source_fails_closed(tmp_path):
    with pytest.raises(FileNotFoundError):
        lane.stage_engine_config(tmp_path / "home", tmp_path / "nope.yaml")


def test_empty_source_fails_closed(tmp_path):
    with pytest.raises(ValueError):
        lane.stage_engine_config(tmp_path / "home", _source(tmp_path, "   \n"))


def test_symlinked_source_is_refused(tmp_path):
    """配置源是符号链接一律拒读：评审通道的凭据不能被指到别处。

    用 ``O_NOFOLLOW`` 打开（不是先 lstat 再按路径读）——检查与使用是同一个对象，没有替换窗口。
    """
    real = _source(tmp_path)
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    with pytest.raises((ValueError, OSError)):
        lane.stage_engine_config(tmp_path / "home", link)
    assert not (tmp_path / "home" / "config.yaml").exists()


def test_failed_write_leaves_no_temp_file(tmp_path, monkeypatch):
    """写盘失败必须清场：临时文件里有凭据，不能留在工人 home（红队 r1 high）。"""
    home = tmp_path / "hermes-home"
    home.mkdir()

    def boom(_fd, _data):
        raise OSError("disk full")

    monkeypatch.setattr(lane.os, "write", boom)
    with pytest.raises(OSError):
        lane.stage_engine_config(home, _source(tmp_path))
    leftovers = sorted(p.name for p in home.iterdir())
    assert leftovers == [], leftovers


def test_failed_rename_leaves_no_temp_file(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()

    def boom(*_args, **_kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(lane.os, "replace", boom)
    with pytest.raises(OSError):
        lane.stage_engine_config(home, _source(tmp_path))
    assert sorted(p.name for p in home.iterdir()) == []


def test_directory_source_is_refused(tmp_path):
    with pytest.raises(ValueError):
        lane.stage_engine_config(tmp_path / "home", tmp_path)


def test_symlinked_home_is_refused(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "home"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        lane.stage_engine_config(link, _source(tmp_path))
    assert list(target.iterdir()) == []


def test_preplaced_symlink_target_is_not_followed(tmp_path):
    """home 里预置指向外部的 config.yaml：写入走 rename，绝不顺着符号链接写到外面。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("secret: keep\n", encoding="utf-8")
    (home / "config.yaml").symlink_to(outside)
    lane.stage_engine_config(home, _source(tmp_path))
    assert outside.read_text(encoding="utf-8") == "secret: keep\n"
    assert not (home / "config.yaml").is_symlink()


def test_reviewer_stages_config_before_running(tmp_path, monkeypatch):
    """评审通道：配置来源缺失时必须变成 ReviewUnavailable，而不是起一个注定 401/Unknown provider 的子进程。"""
    import redteam_gate as rg

    reviewer = rg.DelegationReviewer(
        timeout_s=5.0, environ={"JARVIS_TASK_ENGINE_CONFIG": str(tmp_path / "missing.yaml")}
    )
    with pytest.raises(rg.ReviewUnavailable) as error:
        reviewer(model="m", provider="77api", messages=[{"role": "user", "content": "x"}])
    # 配置缺失在「起进程之前」就被拒绝；不起进程自然也不会产出 result
    assert str(error.value).startswith("moa_engine_config")


def test_fifo_source_does_not_block(tmp_path):
    """配置源是无人写入的 FIFO 时必须立刻 fail closed，不能挂在 open 上（红队 r2 high）。"""
    fifo = tmp_path / "config.fifo"
    os.mkfifo(fifo)
    with pytest.raises((ValueError, OSError)):
        lane.stage_engine_config(tmp_path / "home", fifo)


def test_directory_fsync_failure_rolls_back(tmp_path, monkeypatch):
    """rename 成功但目录 fsync 失败：必须把已落地的 config.yaml 回滚掉（红队 r2 high）。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    real_fsync = lane.os.fsync
    calls = {"n": 0}

    def flaky(fd):
        calls["n"] += 1
        if calls["n"] == 1:      # 文件 fsync：正常
            return real_fsync(fd)
        raise OSError("dir fsync failed")

    monkeypatch.setattr(lane.os, "fsync", flaky)
    with pytest.raises(OSError):
        lane.stage_engine_config(home, _source(tmp_path))
    assert sorted(p.name for p in home.iterdir()) == [], "落地副本必须被回滚"


def test_failed_cleanup_is_reported(tmp_path, monkeypatch):
    """清理失败不得被吞：调用方必须知道「凭据副本可能还在盘上」（红队 r3 high）。"""
    home = tmp_path / "hermes-home"
    home.mkdir()

    monkeypatch.setattr(lane.os, "write", lambda _fd, _data: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(lane.os, "unlink", lambda *a, **k: (_ for _ in ()).throw(OSError("unlink denied")))
    with pytest.raises(lane.EngineConfigCleanupFailed) as error:
        lane.stage_engine_config(home, _source(tmp_path))
    assert "cleanup_failed" in str(error.value)


def test_preexisting_collision_is_not_deleted(tmp_path, monkeypatch):
    """O_EXCL 创建失败（同名预置文件）时，绝不能删那个不是本次创建的文（红队 r3 high）。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    unlinked: list = []
    real_unlink = lane.os.unlink

    def record(path, *args, **kwargs):
        unlinked.append(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(lane.os, "unlink", record)
    real_open = lane.os.open

    def collide(path, flags, mode=0o777, *, dir_fd=None):
        if str(path).startswith(".config."):
            raise FileExistsError(17, "File exists")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(lane.os, "open", collide)
    with pytest.raises(FileExistsError):
        lane.stage_engine_config(home, _source(tmp_path))
    assert unlinked == [], f"不该删任何文件，实际删了 {unlinked}"


def test_oversized_source_is_refused(tmp_path):
    """配置源没有上限等于让坏源在起进程前耗尽内存（红队 r4 high）。"""
    big = tmp_path / "config.yaml"
    big.write_bytes(b"a" * (lane.MAX_ENGINE_CONFIG_BYTES + 1))
    with pytest.raises(ValueError) as error:
        lane.stage_engine_config(tmp_path / "home", big)
    assert "too_large" in str(error.value)
    assert not (tmp_path / "home" / "config.yaml").exists()


def test_growing_source_is_cut_off(tmp_path, monkeypatch):
    """st_size 小但读的过程中增长：边读边裁，超过上限立刻拒。"""
    path = _source(tmp_path, "providers: {}\n")
    # 永远返回满块：文件「看起来」在持续增长，读到上限必须立刻拒（不能一直读下去）
    monkeypatch.setattr(lane.os, "read", lambda _fd, _size: b"x" * 65536)
    with pytest.raises(ValueError) as error:
        lane.stage_engine_config(tmp_path / "home", path)
    assert "too_large" in str(error.value)
