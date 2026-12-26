"""通过 Arke 的 Windows 集成接口读取窗口和恢复普通目录标签。"""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import winreg

import win32api
import win32con
import win32gui
import win32process

from app.constants import WAIT_INTERVAL, WAIT_TIMEOUT


_ARKE_CLSID = "{8F3B6C21-4E7A-4D2B-9C5E-A1D04F7E3340}"
_EXPLORER_CLSID = "{11dbb47c-a525-400b-9e80-a54615a090c0}"
_UNINSTALL_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    r"\{3593FF9D-559F-4CAF-98F5-21A310C846D4}_is1"
)
_COPYDATA = 0x454B5241
_WINDOW_TIMEOUT = 12.0
_STARTUP_SETTLE = 0.4
_USER32 = ctypes.windll.user32


class _CopyData(ctypes.Structure):
    _fields_ = [
        ("tag", ctypes.c_size_t),
        ("size", wintypes.DWORD),
        ("data", ctypes.c_void_p),
    ]


_send = _USER32.SendMessageTimeoutW
_send.argtypes = (
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
)
_send.restype = wintypes.LPARAM
_find_window = _USER32.FindWindowExW
_find_window.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
_find_window.restype = wintypes.HWND


def window_handles():
    handles = []
    hwnd = None
    while True:
        hwnd = _find_window(None, hwnd, "ArkeWindow", None)
        if not hwnd or hwnd in handles:
            return handles
        handles.append(hwnd)


def request(hwnd, cmd, **params):
    """用当前线程的临时消息窗口接收 Arke 的同步回复。"""
    reply = None

    def receive(window, message, sender, address):
        nonlocal reply
        if message == win32con.WM_COPYDATA and sender == hwnd and address:
            payload = _CopyData.from_address(address)
            if payload.tag == _COPYDATA and 0 < payload.size <= 16 * 1024 * 1024:
                reply = ctypes.string_at(payload.data, payload.size)
                return 1
        return win32gui.DefWindowProc(window, message, sender, address)

    # 用唯一的类名，避免手动保存与恢复线程同时请求时互相覆盖回调。
    window_class = win32gui.WNDCLASS()
    window_class.hInstance = win32api.GetModuleHandle(None)
    window_class.lpszClassName = f"ExplorerSessionSaver.Arke.{win32api.GetCurrentThreadId()}"
    window_class.lpfnWndProc = receive
    atom = win32gui.RegisterClass(window_class)
    try:
        receiver = win32gui.CreateWindowEx(
            0, atom, "", 0, 0, 0, 0, 0, -3, 0, window_class.hInstance, None,
        )
        try:
            body = ctypes.create_string_buffer(json.dumps(
                {"v": 1, "cmd": cmd, **params}, ensure_ascii=False,
            ).encode("utf-8"))
            payload = _CopyData(_COPYDATA, len(body) - 1, ctypes.addressof(body))
            result = ctypes.c_size_t()
            _send(hwnd, win32con.WM_COPYDATA, receiver, ctypes.addressof(payload),
                  win32con.SMTO_ABORTIFHUNG, 750, ctypes.byref(result))
        finally:
            win32gui.DestroyWindow(receiver)
    finally:
        win32gui.UnregisterClass(atom, window_class.hInstance)
    try:
        response = json.loads(reply) if reply else None
    except (UnicodeError, ValueError):
        response = None
    return response if isinstance(response, dict) and response.get("v") == 1 else {}


def state(*, strict=False):
    """每个 Arke 进程查询一次，合并其窗口状态。"""
    windows = {}
    answered = set()
    failed = set()
    for hwnd in window_handles():
        if not win32gui.IsWindow(hwnd):
            continue
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except win32api.error:
            continue
        if pid in answered:
            continue
        response = request(hwnd, "state", selection=False)
        if not isinstance(response.get("windows"), list):
            failed.add(pid)
            continue
        answered.add(pid)
        for window in response["windows"]:
            windows[int(window["hwnd"], 16)] = window
    if strict and failed - answered:
        raise OSError("Arke did not answer the window state request")
    return windows


def _registry_value(key, name="", *, root=winreg.HKEY_CLASSES_ROOT):
    try:
        with winreg.OpenKey(root, key) as handle:
            value, _ = winreg.QueryValueEx(handle, name)
            return os.path.expandvars(value) if isinstance(value, str) else ""
    except OSError:
        return ""


def _command_exe(command):
    match = re.match(r'^\s*"?(.+?\.exe)(?=["\s]|$)', command, re.IGNORECASE)
    return match[1] if match else ""


def _is_arke_exe(exe):
    return bool(re.fullmatch(r"arke(?:-[\w.]+)?\.exe", Path(exe).name, re.IGNORECASE))


def _association(file_class):
    """查询 Shell 用于打开该类文件夹的可执行文件。"""
    query = ctypes.windll.shlwapi.AssocQueryStringW
    output = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(output))
    if query(0, 2, ctypes.c_wchar_p(file_class), None, output, ctypes.byref(size)) == 0:
        return output.value
    return ""


def folder_handler(path):
    file_class = "Drive" if os.path.splitdrive(path)[1] in ("\\", "/") else "Directory"
    for name in (file_class, "Folder"):
        verb = _registry_value(fr"{name}\shell") or "open"
        command_key = fr"{name}\shell\{verb}\command"
        delegate = _registry_value(command_key, "DelegateExecute")
        if delegate.casefold() == _ARKE_CLSID.casefold():
            return "arke", _command_exe(
                _registry_value(fr"CLSID\{_ARKE_CLSID}\LocalServer32"))
        if delegate and delegate.casefold() != _EXPLORER_CLSID:
            return "shell", ""
        exe = _command_exe(_registry_value(command_key)) or _association(name)
        if _is_arke_exe(exe):
            return "arke", exe
        if exe and Path(exe).name.casefold() not in ("explorer.exe", "rundll32.exe"):
            return "shell", ""
    return "explorer", ""


def find_executable(configured="", associated=""):
    if configured:
        path = Path(configured)
        return str(path) if path.is_absolute() and path.is_file() else ""
    if associated and Path(associated).is_absolute() and Path(associated).is_file():
        return associated
    for hwnd in window_handles():
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            process = win32api.OpenProcess(0x1000, False, pid)
            try:
                query = ctypes.windll.kernel32.QueryFullProcessImageNameW
                query.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                                  wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
                output = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(output))
                if query(int(process), 0, output, ctypes.byref(size)):
                    return output.value
            finally:
                process.Close()
        except (OSError, win32api.error):
            continue
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        location = _registry_value(_UNINSTALL_KEY, "InstallLocation", root=hive)
        if location and Path(location).is_absolute():
            path = Path(location) / "arke.exe"
            if path.is_file():
                return str(path)
    for base in (os.getenv("LOCALAPPDATA"), os.getenv("ProgramFiles"), os.getenv("ProgramW6432")):
        if base:
            for subdir in ("Programs/Arke", "Arke"):
                path = Path(base) / subdir / "arke.exe"
                if path.is_file():
                    return str(path)
    return shutil.which("arke.exe") or ""


def _folder_paths(window):
    return [tab["panes"][0]["location"].get("path", "")
            if len(tab.get("panes", [])) == 1
            and tab["panes"][0]["location"]["kind"] == "folder" else ""
            for tab in window.get("tabs", [])]


def _path_key(path):
    return os.path.normcase(os.path.normpath(path))


def _wait_for(get_result, cancel_check, timeout=WAIT_TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not (cancel_check and cancel_check()):
        result = get_result()
        if result:
            return result
        time.sleep(WAIT_INTERVAL)
    return None


def restore_group(items, exe, cancel_check=None, *, used_hwnds=()):
    """恢复同一窗口的目录，返回目标窗口句柄及实际恢复成功的条目索引。"""
    saved_paths = [_path_key(str(item.get("Path", ""))) for item in items]
    success = []
    first_folder = 0
    hwnd = None
    for index, item in enumerate(items):
        if cancel_check and cancel_check():
            break
        path = str(item.get("Path", ""))
        if not os.path.isabs(path) or (not path.startswith("\\\\") and not Path(path).is_dir()):
            continue
        if hwnd is None:
            opened = _new_folder_window(exe, path, cancel_check, saved_paths, used_hwnds)
            if opened is None:
                break
            hwnd, first_folder, reused = opened
            if reused:
                success = list(range(len(items)))
                break
        else:
            before = _folder_keys(_window_state(hwnd))
            if not before:
                break
            if not request(hwnd, "open", path=path, new_tab=True).get("ok"):
                continue

            found = _wait_for(
                lambda: _folder_keys(_window_state(hwnd)) == before + [_path_key(path)],
                cancel_check,
            )
            if not found:
                break
        success.append(index)
    if hwnd and success:
        active = next((i for i, index in enumerate(success) if items[index].get("ActiveTab")), None)
        if active is None:
            return hwnd, success
        window = _window_state(hwnd)
        tabs = window.get("tabs", [])
        folder_tabs = [i for i, path in enumerate(_folder_paths(window)) if path]
        current = next((i for i, tab in enumerate(tabs) if tab.get("active")), None)
        if current is not None and len(folder_tabs) >= first_folder + len(success):
            target = folder_tabs[first_folder + active]
            for step in range(1, (current - target) % len(tabs) + 1):
                i = (current - step) % len(tabs)
                if cancel_check and cancel_check():
                    break
                if not request(hwnd, "run", id="prev_tab").get("ok"):
                    break
                if not _wait_for(
                    lambda: any(index == i and tab.get("active")
                                for index, tab in enumerate(_window_state(hwnd).get("tabs", []))),
                    cancel_check,
                ):
                    break
    return hwnd, success


def _window_state(hwnd):
    return next((window for window in request(hwnd, "state", selection=False).get("windows", [])
                 if int(window["hwnd"], 16) == hwnd), {})


def _folder_keys(window):
    return [_path_key(path) for path in _folder_paths(window) if path]


def _new_folder_window(exe, path, cancel_check, saved_paths, used_hwnds):
    def new_window(previous):
        windows = [(hwnd, window) for hwnd, window in state().items() if hwnd not in previous]
        return windows[0] if len(windows) == 1 else None

    before = state()
    cold = not before
    if not before:
        if not exe:
            raise OSError("Arke executable not found")
        # 不附带目录，让 Arke 先续开自己的会话，以免启动时顺带创建重复窗口。
        subprocess.Popen([exe, "--new-window"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        last = None
        changed_at = time.monotonic()

        def settled():
            nonlocal last, changed_at
            windows = state()
            if windows != last:
                last = windows
                changed_at = time.monotonic()
            if windows and time.monotonic() - changed_at >= _STARTUP_SETTLE:
                return windows
            return None

        opened = _wait_for(settled, cancel_check, _WINDOW_TIMEOUT)
        if not opened:
            return None
        before = opened
    for hwnd, window in before.items():
        if hwnd not in used_hwnds and _folder_keys(window) == saved_paths:
            return hwnd, 0, True
    if cancel_check and cancel_check():
        return None
    opened = None
    if cold and len(before) == 1:
        hwnd, window = next(iter(before.items()))
        tabs = window.get("tabs", [])
        # 启动后的主页可以直接作为第一个恢复窗口使用。
        if any(tab.get("active") and len(tab.get("panes", [])) == 1
               and tab["panes"][0]["location"]["kind"] == "home" for tab in tabs):
            if not _folder_keys(window):
                opened = hwnd, window
    if opened is None:
        host = next(iter(before))
        if not request(host, "run", id="new_window").get("ok"):
            return None
        opened = _wait_for(lambda: new_window(before), cancel_check, _WINDOW_TIMEOUT)
    if opened is None:
        return None
    hwnd, window = opened
    tabs = window.get("tabs", [])
    if not tabs:
        return None
    tab_index = next((i for i, tab in enumerate(tabs) if tab.get("active")), 0)
    folders = _folder_paths(window)
    if _path_key(folders[tab_index]) != _path_key(path):
        if not request(hwnd, "open", path=path).get("ok"):
            return None

        def navigated():
            current = _folder_paths(_window_state(hwnd))
            return len(current) > tab_index and _path_key(current[tab_index]) == _path_key(path)

        if not _wait_for(navigated, cancel_check):
            return None
    return hwnd, sum(bool(folder) for folder in folders[:tab_index]), False
