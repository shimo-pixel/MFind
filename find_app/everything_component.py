"""Locate the local Everything executable and launch its optional setup."""
import os
from pathlib import Path
import subprocess
import sys

VENDOR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "vendor" / "everything"
ES = VENDOR / "es.exe"


def installed_executable():
    if os.name != "nt":
        return None
    import winreg
    candidates = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for access in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY, winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
            for key_name in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Everything.exe",
                             r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Everything"):
                try:
                    with winreg.OpenKey(hive, key_name, 0, access) as key:
                        if "\\App Paths\\" in key_name:
                            value = winreg.QueryValueEx(key, "")[0]
                            candidates.append(Path(os.path.expandvars(value.strip('"'))))
                        else:
                            value = winreg.QueryValueEx(key, "InstallLocation")[0]
                            candidates.append(Path(os.path.expandvars(value.strip('"'))) / "Everything.exe")
                except OSError:
                    pass
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if value := os.getenv(name):
            candidates.append(Path(value) / "Everything" / "Everything.exe")
            if name == "LOCALAPPDATA":
                candidates.append(Path(value) / "Programs" / "Everything" / "Everything.exe")
    return next((p for p in candidates if p.is_absolute() and p.is_file()), None)


def install_component():
    """Install the bundled component with the official silent defaults."""
    import ctypes
    from ctypes import wintypes as w

    if os.name != "nt":
        raise OSError("Everything 安装组件仅适用于 Windows。")
    if installed_executable():
        return "已检测到 Everything，将复用现有安装。"
    package = VENDOR / "Everything-Setup.exe"
    if not package.is_file():
        raise OSError("安装包缺少 Everything 组件。")
    if ES.is_file():
        for instance in ((), ("-instance", "1.5a")):
            try:
                result = subprocess.run([str(ES), *instance, "-get-everything-version"],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=4,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                if result.returncode == 0:
                    return "检测到可用的 Everything，将直接复用。"
            except subprocess.TimeoutExpired:
                continue

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("mask", w.ULONG), ("owner", w.HWND),
                    ("verb", w.LPCWSTR), ("file", w.LPCWSTR), ("parameters", w.LPCWSTR),
                    ("directory", w.LPCWSTR), ("show", ctypes.c_int), ("instance", w.HINSTANCE),
                    ("id_list", ctypes.c_void_p), ("class_name", w.LPCWSTR), ("class_key", w.HKEY),
                    ("hotkey", w.DWORD), ("icon", w.HANDLE), ("process", w.HANDLE)]

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    launch = shell.ShellExecuteExW
    launch.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    launch.restype = w.BOOL
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    wait = kernel.WaitForSingleObject
    wait.argtypes = [w.HANDLE, w.DWORD]
    wait.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    info = ShellExecuteInfo(size=ctypes.sizeof(ShellExecuteInfo), mask=0x40,
                            verb="runas", file=str(package), parameters="/S",
                            directory=str(package.parent), show=0)
    if not launch(ctypes.byref(info)):
        if ctypes.get_last_error() == 1223:
            return "已跳过 Everything 安装。MFind 的目录检索可用。"
        raise ctypes.WinError(ctypes.get_last_error())
    if not info.process:
        raise OSError("无法确认 Everything 安装结果。")
    try:
        code = w.DWORD()
        if wait(info.process, 0xffffffff) != 0 or not kernel.GetExitCodeProcess(info.process, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value or not installed_executable():
            return "Everything 安装未完成。MFind 的目录检索可用。"
        return "Everything 已安装。首次文件名检索时将按需启动并建立索引。"
    finally:
        kernel.CloseHandle(info.process)
