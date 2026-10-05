"""自动保存离线回归：不操作真实资源管理器或会话目录。"""
import json
from types import SimpleNamespace

import pytest
from app.app_core import AppCore
from app import session_manager as sm


def make_core():
    core = SimpleNamespace(_last_snapshot=None, cleanups=0)
    core._take_snapshot = lambda windows=None: AppCore._take_snapshot(core, windows)
    def cleanup():
        core.cleanups += 1
    core._cleanup_old_autosaves = cleanup
    return core


def window(path, gid=1, left=0):
    return {"Path": path, "GroupId": gid, "Left": left}


def test_empty_then_reopen(session_dir, monkeypatch):
    core = make_core()
    state = [window("A")]
    monkeypatch.setattr(sm, "get_open_windows", lambda **kwargs: list(state))
    monkeypatch.setattr(sm, "generate_session_name", lambda: "test")
    core._last_snapshot = core._take_snapshot()
    state.clear()
    AppCore._auto_save(core)
    AppCore._auto_save(core)
    assert list(session_dir.iterdir()) == []
    assert core.cleanups == 0
    state.append(window("A"))
    AppCore._auto_save(core)
    assert json.loads((session_dir / "auto_test.json").read_text("utf-8")) == state
    assert core.cleanups == 1


def test_unchanged_and_reordered_windows(session_dir, monkeypatch):
    core = make_core()
    core._last_snapshot = core._take_snapshot([window("A", 1), window("B", 2)])
    monkeypatch.setattr(sm, "get_open_windows", lambda **kwargs: [window("B", 1), window("A", 2)])
    AppCore._auto_save(core)
    assert list(session_dir.iterdir()) == []


@pytest.mark.parametrize("changed", [
    [window("B")], [window("A", left=10)],
    [window("A"), window("B")],
])
def test_actual_change_uses_one_capture(session_dir, monkeypatch, changed):
    core = make_core()
    core._last_snapshot = core._take_snapshot([window("A")])
    calls = []
    def capture(**kwargs):
        calls.append(kwargs)
        assert len(calls) == 1
        return changed
    monkeypatch.setattr(sm, "get_open_windows", capture)
    monkeypatch.setattr(sm, "generate_session_name", lambda: "test")
    AppCore._auto_save(core)
    assert calls == [{"strict": True}]
    assert json.loads((session_dir / "auto_test.json").read_text("utf-8")) == changed
    assert core._last_snapshot == core._take_snapshot(changed)


def test_grouping_and_duplicates_remain_significant():
    core = make_core()
    assert core._take_snapshot([window("A"), window("B")]) != core._take_snapshot([window("A", 1), window("B", 2)])
    assert core._take_snapshot([window("A")]) != core._take_snapshot([window("A"), window("A")])


def test_capture_failure_preserves_baseline(session_dir, monkeypatch):
    core = make_core()
    core._last_snapshot = "baseline"
    def fail(**kwargs):
        raise RuntimeError("capture failed")
    monkeypatch.setattr(sm, "get_open_windows", fail)
    AppCore._auto_save(core)
    assert core._last_snapshot == "baseline"
    assert list(session_dir.iterdir()) == []


def test_write_failure_retries(session_dir, monkeypatch):
    core = make_core()
    core._last_snapshot = "baseline"
    monkeypatch.setattr(sm, "get_open_windows", lambda **kwargs: [window("A")])
    attempts = []
    def fail(*args, **kwargs):
        attempts.append(kwargs)
        raise OSError("write failed")
    monkeypatch.setattr(sm, "save_session", fail)
    AppCore._auto_save(core)
    AppCore._auto_save(core)
    assert len(attempts) == 2
    assert core._last_snapshot == "baseline"
    assert core.cleanups == 0


def test_strict_capture_reports_enumeration_failure(monkeypatch):
    monkeypatch.setattr(sm, "_init_com", lambda: False)
    def fail():
        raise RuntimeError("shell failed")
    monkeypatch.setattr(sm, "_get_shell", fail)
    assert sm.get_open_windows() == []
    with pytest.raises(RuntimeError):
        sm.get_open_windows(strict=True)
