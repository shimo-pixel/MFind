"""Windows desktop integration, with portable fallbacks for development."""
import ctypes as ct
import os
import shutil
import subprocess
from ctypes import wintypes as wt
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

SCRIPTS = {".bat", ".cmd", ".py", ".pyw", ".js", ".ps1", ".sh", ".php", ".rb"}


def center(window, owner, *, modal=True):
    window.transient(owner)
    window.update_idletasks()
    width, height = window.winfo_reqwidth(), window.winfo_reqheight()
    x = owner.winfo_rootx() + (owner.winfo_width() - width) // 2
    y = owner.winfo_rooty() + (owner.winfo_height() - height) // 2
    left, top, right, bottom = 0, 0, owner.winfo_screenwidth(), owner.winfo_screenheight()
    if os.name == "nt":
        class Monitor(ct.Structure):
            _fields_ = [("size", wt.DWORD), ("bounds", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]

        user = ct.windll.user32
        user.MonitorFromWindow.restype = wt.HANDLE
        info = Monitor()
        info.size = ct.sizeof(info)
        handle = user.MonitorFromWindow(wt.HWND(owner.winfo_id()), 2)
        if user.GetMonitorInfoW(wt.HANDLE(handle), ct.byref(info)):
            area = info.work
            left, top, right, bottom = area.left, area.top, area.right, area.bottom
    x = max(left, min(x, right - width - 12))
    y = max(top, min(y, bottom - height - 42))
    # Tk treats negative geometry offsets as distances from the opposite edge.
    window.geometry(f"+{max(0, x)}+{max(0, y)}")
    window.deiconify()
    if modal and not window.winfo_viewable():
        window.wait_visibility()
    if os.name == "nt":
        user.GetAncestor.restype = wt.HWND
        handle = wt.HWND(user.GetAncestor(wt.HWND(window.winfo_id()), 2))
        rect = wt.RECT()
        if handle and user.GetWindowRect(handle, ct.byref(rect)):
            width, height = rect.right - rect.left, rect.bottom - rect.top
            x = max(left, min(owner.winfo_rootx() + (owner.winfo_width()-width)//2, right-width))
            y = max(top, min(owner.winfo_rooty() + (owner.winfo_height()-height)//2, bottom-height))
            user.SetWindowPos(handle, None, x, y, 0, 0, 0x15)
    if modal:
        window.grab_set()
    window.focus_set()


def code_path():
    folders = [Path(os.environ[k]) / name for k, name in [
        ("LOCALAPPDATA", "Programs/Microsoft VS Code"), ("ProgramFiles", "Microsoft VS Code"),
        ("ProgramFiles(x86)", "Microsoft VS Code")] if os.environ.get(k)]
    command = shutil.which("code")
    if command:
        folders.extend([Path(command).parent, Path(command).parent.parent])
    return next((str(p / "Code.exe") for p in folders if (p / "Code.exe").is_file()), None)


def default_application(suffix):
    if os.name == "nt":
        text = ct.create_unicode_buffer(512)
        size = wt.DWORD(len(text))
        if ct.windll.shlwapi.AssocQueryStringW(0, 4, suffix, None, text, ct.byref(size)) == 0:
            return text.value
    return "系统默认应用"


def choose_application(owner, path, current=None):
    dialog = tk.Toplevel(owner)
    dialog.withdraw()
    dialog.title("打开方式")
    dialog.resizable(False, False)
    frame = ttk.Frame(dialog, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="选择用于打开此文件的应用", style="Section.TLabel").pack(anchor="w")
    ttk.Label(frame, text=path.name, wraplength=410, style="Muted.TLabel").pack(anchor="w", pady=(5, 14))
    code = code_path()
    choices = [("notepad", "记事本")] if path.suffix.lower() in SCRIPTS else []
    if path.suffix.lower() not in SCRIPTS:
        choices.append(("system", default_application(path.suffix) + "（系统默认）"))
    if code:
        choices.append((code, "Visual Studio Code"))
    if not any(key == "notepad" for key, _ in choices):
        choices.append(("notepad", "记事本"))
    if current and current not in dict(choices) and Path(current).is_file():
        choices.append((current, Path(current).name))
    choice = tk.StringVar(value=current if current in dict(choices) else choices[0][0])
    remember = tk.BooleanVar(value=True)
    answer = []
    for key, label in choices:
        ttk.Radiobutton(frame, text=label, variable=choice, value=key).pack(anchor="w", pady=5)
    other = tk.StringVar(value="选择其他应用程序…")

    def browse():
        app = filedialog.askopenfilename(parent=dialog, title="选择应用程序", filetypes=[("应用程序", "*.exe")])
        if app:
            choice.set(app)
            other.set("已选择 " + Path(app).name)

    ttk.Button(frame, textvariable=other, command=browse).pack(anchor="w", pady=5)
    ttk.Checkbutton(frame, text=f"在 MFind 中记住 {path.suffix} 的打开方式",
                    variable=remember).pack(anchor="w", pady=14)
    buttons = ttk.Frame(frame)
    buttons.pack(fill="x")

    def accept(*_):
        answer.append((choice.get(), remember.get()))
        dialog.destroy()

    ttk.Button(buttons, text="打开", command=accept).pack(side="right")
    ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right", padx=8)
    dialog.bind("<Return>", accept)
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    center(dialog, owner)
    owner.wait_window(dialog)
    return answer[0] if answer else None


def launch(path, application):
    if not path.exists():
        raise OSError("文件或目录已移动，请更新索引。")
    if application == "system":
        if not path.is_dir() and path.suffix.lower() in SCRIPTS:
            raise OSError("脚本文件请使用编辑器打开。")
        if os.name == "nt":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", str(path)])
    elif application == "notepad":
        executable = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/notepad.exe"
        subprocess.Popen([str(executable), str(path)])
    else:
        exe = Path(application)
        if not exe.is_absolute() or exe.suffix.lower() != ".exe" or not exe.is_file():
            raise OSError("所选应用不可用，请重新选择。")
        subprocess.Popen([str(exe), str(path)])


def shell_icon(extension, folder=False, size=16):
    """Read the small associated icon by type, without opening the indexed file."""
    if os.name != "nt":
        return None
    from PIL import Image, ImageTk

    class FileInfo(ct.Structure):
        _fields_ = [("icon", wt.HICON), ("index", ct.c_int), ("attributes", wt.DWORD),
                    ("name", wt.WCHAR * 260), ("kind", wt.WCHAR * 80)]

    shell, user, gdi = ct.windll.shell32, ct.windll.user32, ct.windll.gdi32
    info = FileInfo()
    shell.SHGetFileInfoW.restype = ct.c_size_t
    shell.SHGetFileInfoW("folder" if folder else "file" + extension, 16 if folder else 128,
                         ct.byref(info), ct.sizeof(info), 0x111 if size <= 16 else 0x110)
    if not info.icon:
        return None
    gdi.CreateCompatibleDC.restype = gdi.CreateDIBSection.restype = gdi.SelectObject.restype = wt.HANDLE
    dc = wt.HDC(gdi.CreateCompatibleDC(None))
    header = (ct.c_int32 * 10)(40, size, -size, (32 << 16) | 1)
    bits = ct.c_void_p()
    bitmap = wt.HANDLE(gdi.CreateDIBSection(dc, header, 0, ct.byref(bits), None, 0))
    previous = None
    try:
        if not bitmap or not bits.value:
            return None
        previous = wt.HANDLE(gdi.SelectObject(dc, bitmap))
        ct.memset(bits, 0, size*size*4)
        if not user.DrawIconEx(dc, 0, 0, wt.HICON(info.icon), size, size, 0, None, 3):
            return None
        image = Image.frombytes("RGBA", (size, size), ct.string_at(bits, size*size*4), "raw", "BGRA")
        if not image.getbbox():
            return None
        return ImageTk.PhotoImage(image)
    finally:
        if previous:
            gdi.SelectObject(dc, previous)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)
        user.DestroyIcon(wt.HICON(info.icon))
