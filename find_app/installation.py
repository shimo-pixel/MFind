"""Per-user installation, upgrade and removal. User indexes live outside this directory."""
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

VERSION = "1.0.5"
APP_NAME = "MFind"
EXE_NAME = f"{APP_NAME}.exe"
# Keep the old package identity so an existing installation can upgrade in place.
UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\FindDesktopSearch"
MARKER = ".find-install.json"
PRODUCT = "FindDesktopSearch"
PORTABLE_MARKER = "portable.flag"
PORTABLE_DATA = f"{APP_NAME}Data"


def portable_home(executable=None):
    executable = Path(executable or sys.executable)
    folder = executable.resolve().parent
    if (getattr(sys, "frozen", False) or executable.name.lower() == EXE_NAME.lower()) and (
            folder / PORTABLE_MARKER).is_file():
        return folder
    return None


def known_folder(csidl):
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf):
        raise OSError("无法定位 Windows 用户文件夹。")
    return Path(buf.value)


def default_dir():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL) as key:
            path = Path(winreg.QueryValueEx(key, "InstallLocation")[0])
            if (path / MARKER).is_file():
                return path
    except OSError:
        pass
    programs = known_folder(28) / "Programs"
    current, legacy = programs / APP_NAME, programs / "Find"
    return legacy if not (current / MARKER).is_file() and (legacy / MARKER).is_file() else current


def data_paths(base):
    return base / APP_NAME, base / "Find"


def preferred_data_path(base):
    current, legacy = data_paths(base)
    return legacy if not current.exists() and legacy.is_dir() else current


def marker(folder):
    path = folder / MARKER
    if not path.is_file():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("product") != PRODUCT:
        raise ValueError("目标位置不是 MFind 的安装目录。")
    return record


def validate_target(folder):
    if not folder.is_absolute() or folder == Path(folder.anchor):
        raise ValueError("请选择完整的安装目录，不可直接安装到磁盘根目录。")
    if any(folder.is_relative_to(data) or data.is_relative_to(folder)
           for data in (path.resolve() for path in data_paths(known_folder(28)))):
        raise ValueError("请选择独立的程序目录，避免覆盖本地索引。")
    if folder.exists() and (not folder.is_dir() or (not marker(folder) and any(folder.iterdir()))):
        raise ValueError("该目录中已有其他文件，请另选空目录或原安装目录。")


def powershell(script, **values):
    # Paths are passed as data, never interpolated into PowerShell source.
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.Popen([str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                             "$ErrorActionPreference='Stop'\n" + script],
                            env={**os.environ, **{k: str(v) for k, v in values.items()}},
                            cwd=os.environ["SystemRoot"], creationflags=subprocess.CREATE_NO_WINDOW)


def shortcut(exe, link):
    link.parent.mkdir(parents=True, exist_ok=True)
    process = powershell("""
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($env:FIND_LINK)
        $link.TargetPath = $env:FIND_TARGET
        $link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:FIND_TARGET)
        $link.Save()
    """, FIND_LINK=link, FIND_TARGET=exe)
    if process.wait() != 0 or not link.is_file():
        raise OSError("无法创建快捷方式。请检查 Windows PowerShell 是否可用。")


EXPLORER = (r"Software\Classes\Directory\shell\FindDesktopSearch",
            r"Software\Classes\Directory\Background\shell\FindDesktopSearch")
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"


def registry_enabled(path, name=""):
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return bool(winreg.QueryValueEx(key, name)[0])
    except OSError:
        return False


def integration(exe, explorer, startup=None):
    import winreg
    user = winreg.HKEY_CURRENT_USER
    for path, arg in zip(EXPLORER, ("%1", "%V")):
        if explorer:
            with winreg.CreateKey(user, path) as key:
                name = "Find" if exe.name.casefold() == "find.exe" else APP_NAME
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f"使用 {name} 搜索此文件夹")
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, f'"{exe}",0')
            with winreg.CreateKey(user, path + r"\command") as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f'"{exe}" --search-folder "{arg}\\."')
        else:
            for sub in (path + r"\command", path):
                try:
                    winreg.DeleteKey(user, sub)
                except FileNotFoundError:
                    pass
    if startup is not None:
        with winreg.CreateKey(user, RUN) as key:
            if startup:
                winreg.SetValueEx(key, PRODUCT, 0, winreg.REG_SZ, f'"{exe}" --background')
            else:
                try:
                    winreg.DeleteValue(key, PRODUCT)
                except FileNotFoundError:
                    pass
    ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)


def register(folder):
    import winreg

    exe = folder / EXE_NAME
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL) as key:
        for name, value in {
            "DisplayName": APP_NAME, "DisplayVersion": VERSION, "DisplayIcon": str(exe),
            "InstallLocation": str(folder), "UninstallString": f'"{exe}" --uninstall',
        }.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)


def install(source, target, desktop, progress, explorer=None):
    from .windows import running
    if any(running(data) for data in data_paths(known_folder(28))):
        raise OSError("请先从系统托盘退出 MFind 或旧版 Find，再继续安装。")
    if target.is_absolute():
        target = target.resolve()
    validate_target(target)
    old = marker(target)
    if (target / PORTABLE_MARKER).is_file():
        raise ValueError("请选择系统安装目录，便携版目录请单独保留。")
    previous = default_dir()
    if previous.resolve() != target and marker(previous):
        raise ValueError(f"已有安装，请选择原安装目录升级，或先卸载旧版。\n{previous}")
    if not (source / EXE_NAME).is_file():
        raise OSError("安装包缺少 MFind.exe。")
    target.parent.mkdir(parents=True, exist_ok=True)
    start_link = known_folder(2) / f"{APP_NAME}.lnk"
    desk_link = known_folder(16) / f"{APP_NAME}.lnk"
    links = [start_link, desk_link] if desktop else [start_link]
    # Windows paths compare case-insensitively, unlike the manifest's raw strings.
    old_links = {Path(p) for p in old["shortcuts"]} if old else set()
    for path in links:
        if path.exists() and path not in old_links:
            raise OSError(f"同名快捷方式已存在，请先重命名。\n{path}")
    files = [(p, p.relative_to(source)) for p in source.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p, _ in files)
    copied = 0
    # Copy into a sibling first. A failed upgrade never replaces the running application.
    previous_exe = target / "Find.exe" if (target / "Find.exe").is_file() else target / EXE_NAME
    with tempfile.TemporaryDirectory(prefix=".mfind-stage-", dir=target.parent) as tmp:
        stage = Path(tmp) / "new"
        backup = Path(tmp) / "old"
        for src, rel in files:
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            with src.open("rb") as inp, dst.open("wb") as out:
                while chunk := inp.read(1024 * 1024):
                    out.write(chunk)
                    copied += len(chunk)
                    progress(90 * copied / total)
        manifest = dict(product=PRODUCT, version=VERSION, files=[str(rel) for _, rel in files],
                        shortcuts=[str(p) for p in links])
        (stage / MARKER).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        if old:
            # Never delete a user's extra files during an upgrade.
            owned = {Path(p) for p in old["files"]} | {Path(MARKER)}
            for path in target.rglob("*"):
                rel = path.relative_to(target)
                if path.is_file() and rel not in owned:
                    if (stage / rel).exists():
                        raise OSError(f"已有文件与安装内容重名：{rel}")
                    (stage / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, stage / rel)
        if target.exists():
            target.rename(backup)
        saved_links = {}
        try:
            stage.rename(target)
            progress(94)
            for link in links:
                if link in old_links and link.is_file():
                    # Recreate owned shortcuts so Explorer keeps the new capitalization.
                    original = next(path for path in old_links if path == link)
                    saved = Path(tmp) / f"shortcut-{len(saved_links)}.lnk"
                    shutil.copy2(link, saved)
                    saved_links[original] = saved
                    link.unlink()
                shortcut(target / EXE_NAME, link)
            if explorer is not None:
                previous_menu = registry_enabled(EXPLORER[0])
                startup = True if registry_enabled(RUN, PRODUCT) else None
                integration(target / EXE_NAME, explorer, startup)
            register(target)
        except Exception:
            if target.exists():
                target.rename(stage)
            if backup.exists():
                backup.rename(target)
            if explorer is not None and 'previous_menu' in locals():
                integration(previous_exe, previous_menu, startup)
            for link in links:
                if link not in old_links:
                    link.unlink(missing_ok=True)
            for original, saved in saved_links.items():
                original.unlink(missing_ok=True)
                shutil.copy2(saved, original)
            raise
        if old:
            for location in (start_link.parent, desk_link.parent):
                for name in (APP_NAME, "Find", "Find 文件搜索"):
                    link = location / (name + ".lnk")
                    if link not in links and link in old_links:
                        link.unlink(missing_ok=True)
        progress(100)


def uninstall():
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    folder = Path(sys.executable).resolve().parent
    try:
        from .windows import running
        if any(running(data) for data in data_paths(known_folder(28))):
            raise ValueError("请先从系统托盘退出 MFind，再卸载。")
        if folder != default_dir().resolve() or not marker(folder):
            raise ValueError("此副本不属于已安装的 MFind。")
        if not messagebox.askokcancel("卸载 MFind", "移除 MFind 程序和快捷方式？\n\n"
                                     "您的文件、索引和设置将保留在本机。", parent=root):
            return 0
        # The helper waits until this process releases its executable. Delete only
        # manifest files inside the installation, leaving all other files untouched.
        powershell(r"""
        try {
            Wait-Process -Id ([int]$env:FIND_PID) -ErrorAction SilentlyContinue
            $dir = [IO.Path]::GetFullPath($env:FIND_DIR).TrimEnd('\') + '\'
            $manifest = [IO.Path]::Combine($dir,'.find-install.json')
            $meta = [IO.File]::ReadAllText($manifest) | ConvertFrom-Json
            if ($meta.product -ne 'FindDesktopSearch') { throw 'Invalid install manifest' }
            $paths = foreach ($file in $meta.files) {
                $p = [IO.Path]::GetFullPath([IO.Path]::Combine($dir, $file))
                if (!$p.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid path' }
                $p
            }
            foreach ($p in $paths) { [IO.File]::Delete($p) }
            foreach ($link in @($env:FIND_MENU,$env:FIND_DESKTOP,$env:FIND_OLD_MENU,$env:FIND_OLD_DESKTOP)) {
                if ($meta.shortcuts -contains $link) { [IO.File]::Delete($link) }
            }
            foreach ($key in @('HKCU:\Software\Classes\Directory\shell\FindDesktopSearch',
                                 'HKCU:\Software\Classes\Directory\Background\shell\FindDesktopSearch')) {
                Remove-Item -LiteralPath $key -Recurse -ErrorAction SilentlyContinue
            }
            Remove-ItemProperty -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name FindDesktopSearch -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $env:FIND_REG -ErrorAction SilentlyContinue
            [IO.File]::Delete($manifest)
            $paths | ForEach-Object { [IO.Path]::GetDirectoryName($_) } | Sort-Object -Unique -Descending |
                ForEach-Object {
                    $sub = $_
                    while ($sub.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase)) {
                        try { [IO.Directory]::Delete($sub, $false) } catch { break }
                        $sub = [IO.Path]::GetDirectoryName($sub)
                    }
                }
            try { [IO.Directory]::Delete($dir, $false) } catch {}
        } catch {
            Add-Type -AssemblyName System.Windows.Forms
            [Windows.Forms.MessageBox]::Show($_.Exception.Message, 'MFind')
            exit 1
        }
        """, FIND_PID=os.getpid(), FIND_DIR=folder, FIND_REG="HKCU:\\" + UNINSTALL,
                   FIND_MENU=known_folder(2) / f"{APP_NAME}.lnk",
                   FIND_DESKTOP=known_folder(16) / f"{APP_NAME}.lnk",
                   FIND_OLD_MENU=known_folder(2) / "Find 文件搜索.lnk",
                   FIND_OLD_DESKTOP=known_folder(16) / "Find 文件搜索.lnk")
        return 0
    except (OSError, ValueError) as exc:
        messagebox.showerror("无法卸载", str(exc), parent=root)
        return 1
    finally:
        root.destroy()
