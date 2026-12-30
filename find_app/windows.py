"""Win32 bindings. All HWND, menu and COM work is performed on the GUI thread."""
import ctypes as c
from .i18n import tr
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from .keys import parse

ICON = Path(__file__).with_name("MFind.ico")
P, U, I = c.c_void_p, c.c_size_t, c.c_ssize_t
DWORD, UINT = w.DWORD, w.UINT
TRAY = 0x8000 + 28
HOT_ID = 465
if os.name == 'nt':
    user, shell, kernel = c.windll.user32, c.windll.shell32, c.windll.kernel32
    create_mutex = c.WinDLL("kernel32", use_last_error=True).CreateMutexW
    create_mutex.argtypes = [P, w.BOOL, w.LPCWSTR]
    create_mutex.restype = P
    comctl, ole = c.windll.comctl32, c.windll.ole32
    CALLBACK = c.WINFUNCTYPE(I, P, UINT, U, I, U, U)
    comctl.SetWindowSubclass.argtypes = [P, CALLBACK, U, U]
    comctl.RemoveWindowSubclass.argtypes = [P, CALLBACK, U]
    comctl.DefSubclassProc.argtypes = [P, UINT, U, I]
    comctl.DefSubclassProc.restype = I
    for function in (user.GetAncestor, user.CreatePopupMenu, user.LoadImageW,
                     kernel.OpenMutexW):
        function.restype = P


def double_click_settings():
    """Windows double-click interval and half-widths of its hit rectangle."""
    if os.name == "nt":
        return (user.GetDoubleClickTime(), max(1, user.GetSystemMetrics(36) // 2),
                max(1, user.GetSystemMetrics(37) // 2))
    return 500, 3, 3


def initialize():
    if os.name == "nt":
        try:
            user.SetProcessDpiAwarenessContext(P(-4))
        except AttributeError:
            user.SetProcessDPIAware()
        shell.SetCurrentProcessExplicitAppUserModelID("MFind.Desktop.Search")
        ole.OleInitialize(None)


def hwnd(widget):
    return P(user.GetAncestor(P(widget.winfo_id()), 2))


def dpi(widget):
    if os.name == 'nt':
        try:
            return user.GetDpiForWindow(hwnd(widget)) or 96
        except AttributeError:
            pass
    return 96


def mutex_name(data):
    unique = hashlib.sha256(str(data.resolve()).casefold().encode()).hexdigest()[:24]
    return "Local\\FindDesktop-" + unique


def running(data):
    if os.name != 'nt':
        return False
    handle = kernel.OpenMutexW(0x100000, False, mutex_name(data))
    if handle:
        kernel.CloseHandle(P(handle))
    return bool(handle)


class Instance:
    """Only accept folder/window requests from this user's LocalAppData mailbox."""
    def __init__(self, data):
        self.mail = data / 'requests'
        self.mail.mkdir(exist_ok=True)
        self.primary = True
        self.handle = None
        if os.name == "nt":
            self.handle = P(create_mutex(None, False, mutex_name(data)))
            exists = c.get_last_error() == 183
            if not self.handle:
                raise c.WinError()
            self.primary = not exists

    def send(self, request):
        if request["action"] == "background":
            return
        path = self.mail / (uuid.uuid4().hex + '.tmp')
        path.write_text(json.dumps(request), encoding='utf-8')
        path.replace(path.with_suffix('.json'))

    def receive(self):
        for path in sorted(self.mail.glob('*.json')):
            try:
                if time.time() - path.stat().st_mtime < 120 and path.stat().st_size < 262144:
                    msg = json.loads(path.read_text(encoding='utf-8'))
                    if (isinstance(msg, dict) and msg.get("action") in ("wake", "new", "folder")
                            and isinstance(msg.get("folder", ""), str)):
                        yield msg
            except (ValueError, OSError):
                pass
            finally:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def close(self):
        if self.handle:
            kernel.CloseHandle(self.handle)
            self.handle = None


class NotifyIcon(c.Structure):
    _fields_ = [('cbSize', DWORD), ('hWnd', P), ('uID', UINT), ('uFlags', UINT),
                ('uCallbackMessage', UINT), ('hIcon', P), ('szTip', w.WCHAR*128),
                ('dwState', DWORD), ('dwStateMask', DWORD), ('szInfo', w.WCHAR*256),
                ('uVersion', UINT), ('szInfoTitle', w.WCHAR*64), ('dwInfoFlags', DWORD),
                ('guidItem', c.c_byte*16), ('hBalloonIcon', P)]


class Tray:
    def __init__(self, root, events):
        self.events = events
        self.window = hwnd(root)
        self.callback = CALLBACK(self.proc)
        self.hotkey = None
        self.hot_id = HOT_ID
        self.restart = user.RegisterWindowMessageW("TaskbarCreated")
        if not comctl.SetWindowSubclass(self.window, self.callback, 71, 0):
            raise OSError("无法创建托盘消息窗口")
        icon = user.LoadImageW(None, str(ICON), 1, 0, 0, 0x10 | 0x40)
        self.info = NotifyIcon(c.sizeof(NotifyIcon), self.window, 1, 7, TRAY, icon, "MFind")
        self.visible = bool(shell.Shell_NotifyIconW(0, c.byref(self.info)))

    def proc(self, window, msg, wp, lp, uid, ref):
        if msg == self.restart:
            self.visible = bool(shell.Shell_NotifyIconW(0, c.byref(self.info)))
        if msg == 0x312 and wp == self.hot_id:
            self.events.put("wake")
            return 0
        if msg == TRAY:
            if lp == 0x202:
                self.events.put("wake")
            if lp == 0x205:
                self.events.put("tray")
            return 0
        return comctl.DefSubclassProc(window, msg, wp, lp)

    def bind(self, value):
        if value == self.hotkey:
            return
        new_id = HOT_ID + int(self.hot_id == HOT_ID)
        if value:
            _, mods, vk = parse(value)
            if not user.RegisterHotKey(self.window, new_id, mods | 0x4000, vk):
                raise ValueError(f"系统快捷键 {value} 已被占用或不可用，请到工具 → 快捷键设置中更换。")
        if self.hotkey:
            user.UnregisterHotKey(self.window, self.hot_id)
        self.hot_id, self.hotkey = new_id, value

    def popup(self, paused):
        pt = w.POINT()
        user.GetCursorPos(c.byref(pt))
        menu = P(user.CreatePopupMenu())
        try:
            labels = ["显示窗口", "新建窗口", "立即更新全部索引", "恢复定时任务" if paused else "暂停定时任务",
                      "设置", "退出 MFind"]
            for i, name in enumerate(labels, 1):
                user.AppendMenuW(menu, 0, i, tr(name))
            user.SetForegroundWindow(self.window)
            which = user.TrackPopupMenu(menu, 0x102, pt.x, pt.y, 0, self.window, None)
            user.PostMessageW(self.window, 0, 0, 0)
            if which:
                self.events.put(["wake", "new", "update", "pause", "settings", "quit"][which-1])
        finally:
            user.DestroyMenu(menu)

    def close(self):
        self.bind("")
        shell.Shell_NotifyIconW(2, c.byref(self.info))
        comctl.RemoveWindowSubclass(self.window, self.callback, 71)
        if self.info.hIcon:
            user.DestroyIcon(P(self.info.hIcon))


def guid(value):
    return (c.c_ubyte*16).from_buffer_copy(uuid.UUID(value).bytes_le)


def method(obj, slot, *types):
    address = c.cast(obj, c.POINTER(c.POINTER(P))).contents[slot]
    return c.WINFUNCTYPE(c.c_long, P, *types)(address)


def check(hr):
    if hr < 0:
        raise OSError(f"Windows Shell 错误 0x{hr & 0xffffffff:08X}")


class Invoke(c.Structure):
    _fields_ = [('size', DWORD), ('mask', DWORD), ('hwnd', P), ('verb', P),
                ('parameters', P), ('dir', P), ('show', c.c_int), ('hot', DWORD), ('icon', P)]


def context_menu(owner, path, x, y, *, can_invoke=None):
    """Get the real parent IShellFolder and host a single-selection IContextMenu."""
    if os.name != "nt" or not path.exists():
        raise OSError("目标不存在或系统菜单不可用。")
    window = hwnd(owner)
    pidl, parent, child, ctx, ext = (P() for _ in range(5))
    menu = P(user.CreatePopupMenu())
    callback = None
    version = 0
    try:
        check(shell.SHParseDisplayName(str(path), None, c.byref(pidl), 0, None))
        check(shell.SHBindToParent(pidl, guid('000214e6-0000-0000-c000-000000000046'),
                                   c.byref(parent), c.byref(child)))
        get = method(parent, 10, P, UINT, P, P, P, P)
        check(get(parent, window, 1, c.byref(child), guid('000214e4-0000-0000-c000-000000000046'),
                  None, c.byref(ctx)))
        for ver, iid in [(3, 'bcfce0a0-ec17-11d0-8d10-00a0c90f2719'),
                         (2, '000214f4-0000-0000-c000-000000000046')]:
            if method(ctx, 0, P, P)(ctx, guid(iid), c.byref(ext)) >= 0:
                version = ver
                break

        def forward(h, msg, wp, lp, uid, ref):
            if msg in (0x117, 0x2b, 0x2c, 0x120):
                if version == 3:
                    result = I()
                    if method(ext, 7, UINT, U, I, P)(ext, msg, wp, lp, c.byref(result)) == 0:
                        return result.value
                elif version == 2 and method(ext, 6, UINT, U, I)(ext, msg, wp, lp) == 0:
                    return 0
            return comctl.DefSubclassProc(h, msg, wp, lp)

        if version:
            callback = CALLBACK(forward)
            check(0 if comctl.SetWindowSubclass(window, callback, 72, 0) else -1)
        flags = 0x10 | (0x100 if user.GetKeyState(0x10) & 0x8000 else 0)
        check(method(ctx, 3, P, UINT, UINT, UINT, UINT)(ctx, menu, 0, 1, 0x7fff, flags))
        user.SetForegroundWindow(window)
        command = user.TrackPopupMenu(menu, 0x102, x, y, 0, window, None)
        if command:
            if can_invoke and not can_invoke():
                return "blocked"
            verb = c.create_string_buffer(128)
            method(ctx, 5, U, UINT, P, P, UINT)(ctx, command-1, 0, None, verb, 128)
            if verb.value.lower() == b'rename':
                return "rename"
            args = Invoke(c.sizeof(Invoke), 0, window, command - 1, None, None, 1, 0, None)
            check(method(ctx, 4, P)(ctx, c.byref(args)))
            return "delete" if verb.value.lower() == b"delete" else "invoked"
    finally:
        if callback:
            comctl.RemoveWindowSubclass(window, callback, 72)
        user.DestroyMenu(menu)
        for obj in (ext, ctx, parent):
            if obj:
                method(obj, 2)(obj)
        if pidl:
            ole.CoTaskMemFree(pidl)


def bind_sash_cursor(panes, *, defer_resize=False):
    """Set resize cursors only on sashes and optionally move a preview line."""
    normal = "arrow"
    horizontal = panes.cget("orient") == "horizontal"
    resize = "sb_h_double_arrow" if horizontal else "sb_v_double_arrow"
    drag = None

    def reset(*_):
        panes.configure(cursor=normal)

    def update(event):
        panes.configure(cursor=resize if panes.identify(event.x, event.y) else normal)
        return "break"

    def refresh():
        try:
            x, y = panes.winfo_pointerxy()
            if panes.winfo_containing(x, y) is panes:
                panes.configure(cursor=resize if panes.identify(
                    x-panes.winfo_rootx(), y-panes.winfo_rooty()) else normal)
            else:
                reset()
        except (KeyError, RuntimeError):
            reset()

    def start(event):
        nonlocal drag
        sash = panes.identify(event.x, event.y)
        if not sash:
            return None
        i, _ = sash
        pref, following = (panes.nametowidget(name) for name in panes.panes()[i:i+2])
        size = (lambda widget: widget.winfo_width()) if horizontal else (lambda widget: widget.winfo_height())
        room_before = max(0, size(pref) - int(panes.panecget(pref, "minsize")))
        room_after = max(0, size(following) - int(panes.panecget(following, "minsize")))
        drag = i, panes.sash_coord(i), event.x if horizontal else event.y, room_before, room_after
        move(event)
        return "break"

    def proxy_position(event):
        _, (x, y), start_at, before, after = drag
        offset = (event.x if horizontal else event.y) - start_at
        offset = min(after, max(-before, offset))
        return (x+offset, y) if horizontal else (x, y+offset)

    def move(event):
        if drag is not None:
            panes.proxy_place(*proxy_position(event))
            panes.configure(cursor=resize)
            return "break"

    def finish(event):
        nonlocal drag
        if drag is None:
            refresh()
            return None
        i = drag[0]
        x, y = proxy_position(event)
        cancel()
        panes.sash_place(i, x, y)
        refresh()
        return "break"

    def cancel(*_):
        nonlocal drag
        if drag is not None:
            drag = None
            panes.proxy_forget()
        reset()

    panes.bind("<Motion>", update)
    # Let Tk's class bindings handle sashes that resize live.
    panes.bind("<B1-Motion>", move if defer_resize else lambda _: None)
    panes.bind("<B2-Motion>", lambda _: None)
    if defer_resize:
        panes.configure(proxybackground="#6b8faf", proxyborderwidth=0, proxyrelief="flat")
        panes.bind("<ButtonPress-1>", start)
        panes.bind("<ButtonRelease-1>", finish)
    else:
        panes.bind("<ButtonRelease-1>", lambda _: refresh())
    panes.bind("<Enter>", update)
    panes.bind("<Leave>", lambda _: reset() if drag is None else None)
    panes.bind("<Unmap>", cancel)
    panes.bind("<Map>", reset)
    panes.bind("<Configure>", lambda _: refresh() if drag is None else None)
    panes.bind("<FocusOut>", lambda _: reset() if drag is None else None)


def drag_threshold():
    if os.name == "nt":
        return max(2, user.GetSystemMetrics(68)), max(2, user.GetSystemMetrics(69))
    return 5, 5
