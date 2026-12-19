"""测试恢复菜单与托盘的便捷功能。"""

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QThread, Qt
from PySide6.QtWidgets import QApplication, QDialog, QListWidgetItem, QSystemTrayIcon

from app.app_core import AppCore, sm
from app.manage_dialog import ManageDialog


class _FakeLanguageManager:
    def t(self, section, key, *args):
        return key


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _select_session(dialog: ManageDialog, name: str):
    item = QListWidgetItem(name)
    item.setData(Qt.ItemDataRole.UserRole, name)
    dialog.list_widget.addItem(item)
    item.setSelected(True)


def test_restore_menu_stays_open_when_configured(qapp, monkeypatch):
    monkeypatch.setattr("app.manage_dialog.sm.list_sessions", lambda: [])
    restored = []
    dialog = ManageDialog(
        _FakeLanguageManager(),
        on_restore_session=restored.append,
        close_after_restore=False,
    )
    _select_session(dialog, "session-1")

    dialog.restore_selected()

    assert restored == ["session-1"]
    assert dialog.result() == QDialog.DialogCode.Rejected


def test_restore_menu_closes_by_default(qapp, monkeypatch):
    monkeypatch.setattr("app.manage_dialog.sm.list_sessions", lambda: [])
    restored = []
    dialog = ManageDialog(
        _FakeLanguageManager(),
        on_restore_session=restored.append,
    )
    _select_session(dialog, "session-1")

    dialog.restore_selected()

    assert restored == ["session-1"]
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_tray_double_click_opens_restore_menu_only_for_double_click():
    calls = []
    core = SimpleNamespace(manage_sessions=lambda: calls.append("opened"))

    AppCore._on_tray_activated(core, QSystemTrayIcon.ActivationReason.Context)
    assert calls == []

    AppCore._on_tray_activated(core, QSystemTrayIcon.ActivationReason.DoubleClick)
    assert calls == ["opened"]


@pytest.mark.parametrize("indices", [None, [2]])
@pytest.mark.parametrize("fails", [False, True])
def test_restore_worker_delivers_one_result_on_gui_thread(qapp, monkeypatch, indices, fails):
    calls = []
    core = AppCore.__new__(AppCore)
    QObject.__init__(core)
    core._lang_mgr = _FakeLanguageManager()
    core._worker = None

    def restore(*args, progress_callback, cancel_check):
        assert args == (("session-1",) if indices is None else ("session-1", indices))
        assert not cancel_check()
        progress_callback(1, 0, "progress")
        if fails:
            raise sm.SessionError("restore failed")
        return 1, 0, []

    def record(progress, *args):
        calls.append((QThread.currentThread(), args))
        if args[-1] != "progress":
            progress.close()

    monkeypatch.setattr(core, "_on_restore_progress", record)
    monkeypatch.setattr(core, "_on_restore_done", record)
    monkeypatch.setattr(core, "_on_restore_error", record)

    if indices is None:
        monkeypatch.setattr(sm, "restore_session", restore)
        core._restore("session-1")
    else:
        monkeypatch.setattr(sm, "restore_windows_from_session", restore)
        core._restore_partial("session-1", indices)

    assert core._worker.wait(5000)
    qapp.processEvents()

    result = ("session-1", "restore failed") if fails else ("session-1", 1, 0, [])
    assert calls == [(qapp.thread(), (1, 0, "progress")), (qapp.thread(), result)]
    assert core._worker is None
