import ctypes
import json

import pytest
import win32api
import win32con
import win32gui

from app import arke, session_manager as sm


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("target, handler, expected", [
    ("default", "arke", "arke"),
    ("default", "explorer", "explorer"),
    ("arke", "explorer", "arke"),
    ("explorer", "arke", "explorer"),
])
def test_restore_routes_old_sessions_by_current_setting(
    tmp_path, monkeypatch, partial, target, handler, expected,
):
    # 历史会话可能没有来源字段，仍应按当前设置选择恢复目标。
    items = [{"Path": r"C:\Work", "GroupId": 1}, {"Path": r"C:\Docs", "GroupId": 1}]
    (tmp_path / "old.json").write_text(json.dumps(items), encoding="utf-8")
    monkeypatch.setattr(sm, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(sm, "load_config", lambda: {
        "RestoreTarget": target, "ArkeExecutable": r"D:\便携\arke-0.14.0.exe",
    })
    monkeypatch.setattr(arke, "folder_handler", lambda path: (handler, ""))
    monkeypatch.setattr(arke, "find_executable", lambda configured, _: configured)
    monkeypatch.setattr(sm, "_init_com", lambda: False)
    monkeypatch.setattr(sm, "_get_shell", object)
    monkeypatch.setattr(sm, "_apply_window_geometry", lambda *args: None)
    monkeypatch.setattr(sm, "_reapply_window_geometries", lambda *args: None)
    calls = []

    def restore_arke(group, exe, cancel, *, used_hwnds):
        calls.append(("arke", group, exe))
        return 101, [0, 1]

    def restore_explorer(group, shell, windows, *, force_explorer):
        calls.append(("explorer", group, force_explorer))
        return [0, 1], []

    monkeypatch.setattr(arke, "restore_group", restore_arke)
    monkeypatch.setattr(sm, "_restore_group_items", restore_explorer)
    if partial:
        result = sm.restore_windows_from_session("old", [0, 1])
    else:
        result = sm.restore_session("old")
    assert result == (2, 0, [])
    option = r"D:\便携\arke-0.14.0.exe" if expected == "arke" else handler != "explorer"
    assert calls == [(expected, items, option)]


def test_arke_capture_keeps_window_groups_and_tab_order(monkeypatch):
    def tab(path, active=False):
        return {"active": active, "panes": [
            {"location": {"kind": "folder", "path": path}},
        ]}

    class EmptyShell:
        def Windows(self):
            return []

    monkeypatch.setattr(sm, "_get_shell", EmptyShell)
    monkeypatch.setattr(sm, "_capture_window_geometry", lambda hwnd, browser: {"Left": hwnd})
    monkeypatch.setattr(arke, "state", lambda *, strict: {
        101: {"tabs": [tab(r"C:\Work"), tab(r"C:\Docs", True)]},
        102: {"tabs": [tab(r"C:\Work", True)]},
    })
    windows = sm.get_open_windows(strict=True)
    assert [(w["Source"], w["GroupId"], w["TabIndex"], w["ActiveTab"], w["Left"])
            for w in windows] == [
        ("arke", 1, 0, False, 101),
        ("arke", 1, 1, True, 101),
        ("arke", 2, 0, True, 102),
    ]


def test_arke_open_accepts_a_startup_page_between_folder_tabs(monkeypatch, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    tabs = [{"panes": [{"location": {"kind": "folder", "path": str(first)}}]}]
    monkeypatch.setattr(arke, "_new_folder_window", lambda *args: (101, 0, False))
    monkeypatch.setattr(arke, "_window_state", lambda hwnd: {"tabs": tabs})

    def request(hwnd, cmd, *, path, new_tab):
        assert (hwnd, cmd, path, new_tab) == (101, "open", str(second), True)
        tabs.append({"panes": [{"location": {"kind": "other"}}]})
        tabs.append({"panes": [{"location": {"kind": "folder", "path": path}}]})
        return {"ok": True}

    monkeypatch.setattr(arke, "request", request)
    assert arke.restore_group([{"Path": str(first)}, {"Path": str(second)}], "") == (101, [0, 1])


@pytest.mark.parametrize("cold", [False, True])
def test_restore_reuses_arke_window_with_all_saved_tabs(monkeypatch, tmp_path, cold):
    folders = [tmp_path / name for name in ("first", "second")]
    for folder in folders:
        folder.mkdir()
    paths = list(map(str, folders))
    windows = {
        101: {"tabs": [{"panes": [{"location": {"kind": "folder", "path": path}}]}
                       for path in paths]},
        102: {"tabs": [{"panes": [{"location": {"kind": "folder", "path": paths[0]}}]}]},
    }
    running = {} if cold else windows

    def launch(command, **kwargs):
        nonlocal running
        assert command == ["arke.exe", "--new-window"]
        running = windows

    def do_not_open(*args, **kwargs):
        pytest.fail("Restoring an existing group must not create windows or tabs")

    monkeypatch.setattr(arke, "state", lambda: running)
    monkeypatch.setattr(arke, "_STARTUP_SETTLE", 0)
    monkeypatch.setattr(arke.subprocess, "Popen", launch if cold else do_not_open)
    monkeypatch.setattr(arke, "request", do_not_open)
    assert arke.restore_group([{"Path": path} for path in paths], "arke.exe") == (101, [0, 1])


def test_arke_restores_two_identical_groups_to_distinct_windows(monkeypatch, tmp_path):
    path = str(tmp_path)
    window = {"tabs": [{"active": True, "panes": [
        {"location": {"kind": "folder", "path": path}},
    ]}]}
    windows = {101: window}
    monkeypatch.setattr(arke, "state", lambda: windows.copy())

    def request(hwnd, cmd, *, id):
        assert (hwnd, cmd, id) == (101, "run", "new_window")
        windows[102] = window
        return {"ok": True}

    monkeypatch.setattr(arke, "request", request)
    items = [{"Path": path}]
    assert arke.restore_group(items, "") == (101, [0])
    assert arke.restore_group(items, "", used_hwnds={101}) == (102, [0])
    assert arke.restore_group(items, "") == (101, [0])


def test_folder_handler_recognizes_arke_com_registration(monkeypatch):
    def registry(key, name=""):
        if key == r"Folder\shell\open\command" and name == "DelegateExecute":
            return arke._ARKE_CLSID
        if key.endswith("LocalServer32"):
            return r'"D:\Arke Portable\arke-0.14.0.exe"'
        return ""

    monkeypatch.setattr(arke, "_registry_value", registry)
    monkeypatch.setattr(arke, "_association", lambda _: "")
    assert arke.folder_handler(r"C:\Work") == ("arke", r"D:\Arke Portable\arke-0.14.0.exe")


def test_copydata_round_trip_uses_real_windows_messages():
    received = []

    def server(hwnd, message, sender, address):
        if message == win32con.WM_COPYDATA:
            payload = arke._CopyData.from_address(address)
            received.append((payload.tag, json.loads(ctypes.string_at(payload.data, payload.size))))
            body = ctypes.create_string_buffer('{"v":1,"windows":[]}'.encode("utf-8"))
            reply = arke._CopyData(arke._COPYDATA, len(body) - 1, ctypes.addressof(body))
            win32gui.SendMessage(sender, win32con.WM_COPYDATA, hwnd, ctypes.addressof(reply))
            return 1
        return win32gui.DefWindowProc(hwnd, message, sender, address)

    window_class = win32gui.WNDCLASS()
    window_class.hInstance = win32api.GetModuleHandle(None)
    window_class.lpszClassName = "ExplorerSessionSaver.Arke.Test"
    window_class.lpfnWndProc = server
    atom = win32gui.RegisterClass(window_class)
    try:
        hwnd = win32gui.CreateWindowEx(
            0, atom, "", 0, 0, 0, 0, 0, -3, 0, window_class.hInstance, None,
        )
        try:
            assert arke.request(hwnd, "state", selection=False) == {"v": 1, "windows": []}
        finally:
            win32gui.DestroyWindow(hwnd)
    finally:
        win32gui.UnregisterClass(atom, window_class.hInstance)
    assert received == [(arke._COPYDATA, {"v": 1, "cmd": "state", "selection": False})]
