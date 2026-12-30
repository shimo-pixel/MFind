"""Native Windows Shell file drag and drop and Recycle Bin operations."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import shutil
import stat
import struct

from . import windows as win

P = c.c_void_p
HRESULT = c.c_long
COPY = 1
CF_HDROP = 15
DROP = 0x00040100
CANCEL = 0x00040101
UNKNOWN = "00000000-0000-0000-c000-000000000046"
DROP_SOURCE = "00000121-0000-0000-c000-000000000046"
SHELL_FOLDER = "000214e6-0000-0000-c000-000000000046"
DATA_OBJECT = "0000010e-0000-0000-c000-000000000046"
SHELL_ITEM = "43826d1e-e718-42ee-bc55-a1e261c37bfe"


if os.name == "nt":
    win.shell.DragQueryFileW.argtypes = [P, w.UINT, w.LPWSTR, w.UINT]
    win.shell.DragQueryFileW.restype = w.UINT
    win.shell.DragQueryPoint.argtypes = [P, c.POINTER(w.POINT)]
    win.shell.DragAcceptFiles.argtypes = [P, w.BOOL]
    win.shell.DragAcceptFiles.restype = None
    win.shell.DragFinish.argtypes = [P]
    win.shell.DragFinish.restype = None
    win.user.ClientToScreen.argtypes = [P, c.POINTER(w.POINT)]
    win.user.OpenClipboard.argtypes = [w.HWND]
    win.user.GetClipboardData.argtypes = [w.UINT]
    win.user.GetClipboardData.restype = P
    win.user.SetClipboardData.argtypes = [w.UINT, P]
    win.user.SetClipboardData.restype = P
    win.kernel.GlobalAlloc.argtypes = [w.UINT, c.c_size_t]
    win.kernel.GlobalAlloc.restype = P
    for name in ("GlobalLock", "GlobalFree", "GlobalUnlock"):
        getattr(win.kernel, name).argtypes = [P]
    win.kernel.GlobalLock.restype = P
    win.kernel.GlobalFree.restype = P


class CallbackObject:
    """Own the function pointers for one small COM object."""
    def __init__(self, iid, methods):
        self.iids = [bytes(win.guid(value)) for value in (UNKNOWN, iid)]
        self.refs = 1
        signatures = [(HRESULT, (P, c.POINTER(P)), self.query),
                      (w.ULONG, (), self.add_ref), (w.ULONG, (), self.release), *methods]
        self.callbacks = [c.WINFUNCTYPE(result, P, *args)(function)
                          for result, args, function in signatures]
        self.table = (P * len(self.callbacks))(*(c.cast(fn, P) for fn in self.callbacks))
        self.interface = P(c.addressof(self.table))
        self.pointer = c.cast(c.pointer(self.interface), P)

    def query(self, _this, iid, out):
        out[0] = None
        if c.string_at(iid, 16) not in self.iids:
            return -2147467262
        out[0] = self.pointer
        self.add_ref(None)
        return 0

    def add_ref(self, _this):
        self.refs += 1
        return self.refs

    def release(self, _this):
        self.refs -= 1
        return self.refs


@contextmanager
def file_data(widget, path):
    pidl, parent, child, obj = (P() for _ in range(4))
    try:
        win.check(win.shell.SHParseDisplayName(str(path), None, c.byref(pidl), 0, None))
        win.check(win.shell.SHBindToParent(pidl, win.guid(SHELL_FOLDER), c.byref(parent), c.byref(child)))
        get_data = win.method(parent, 10, P, w.UINT, P, P, P, P)
        win.check(get_data(parent, win.hwnd(widget), 1, c.byref(child), win.guid(DATA_OBJECT),
                           None, c.byref(obj)))
        yield obj
    finally:
        for interface in (obj, parent):
            if interface:
                win.method(interface, 2)(interface)
        if pidl:
            win.ole.CoTaskMemFree(pidl)


def drag(widget, path, follow=None):
    if os.name != "nt":
        raise OSError("文件拖放需要 Windows。")

    def continue_drag(_this, escape, keys):
        return CANCEL if escape else 0 if keys & 1 else DROP

    def give_feedback(_this, _effect):
        if follow is not None:
            follow()
        return 0x00040102  # DRAGDROP_S_USEDEFAULTCURSORS

    with file_data(widget, path) as data:
        source = CallbackObject(DROP_SOURCE, [(HRESULT, (w.BOOL, w.DWORD), continue_drag),
                                               (HRESULT, (w.DWORD,), give_feedback)])
        effect = w.DWORD()
        win.user.ReleaseCapture()
        win.check(win.ole.DoDragDrop(data, source.pointer, COPY, c.byref(effect)))

def drop_paths(handle):
    query = win.shell.DragQueryFileW
    paths = []
    for i in range(query(handle, 0xffffffff, None, 0)):
        size = query(handle, i, None, 0)+1
        buffer = c.create_unicode_buffer(size)
        if query(handle, i, buffer, size):
            paths.append(Path(buffer.value))
    return paths


@contextmanager
def file_clipboard(widget):
    if os.name != "nt":
        raise OSError("文件剪贴板需要 Windows。")
    if not win.user.OpenClipboard(win.hwnd(widget)):
        raise OSError("剪贴板暂时被其他程序占用。")
    try:
        yield
    finally:
        win.user.CloseClipboard()


def copy_to_clipboard(widget, paths):
    if os.name != "nt":
        raise OSError("文件剪贴板需要 Windows。")
    data = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    data += ("\0".join(str(path) for path in paths) + "\0\0").encode("utf-16-le")
    handle = win.kernel.GlobalAlloc(2, len(data))
    if not handle:
        raise OSError("无法分配文件剪贴板内存。")
    try:
        pointer = win.kernel.GlobalLock(handle)
        if not pointer:
            raise OSError("无法写入文件剪贴板。")
        try:
            c.memmove(pointer, data, len(data))
        finally:
            win.kernel.GlobalUnlock(handle)
        with file_clipboard(widget):
            if not win.user.EmptyClipboard() or not win.user.SetClipboardData(CF_HDROP, handle):
                raise OSError("无法更新文件剪贴板。")
            handle = None  # Windows now owns the memory.
    finally:
        if handle:
            win.kernel.GlobalFree(handle)


def clipboard_paths(widget):
    with file_clipboard(widget):
        handle = win.user.GetClipboardData(CF_HDROP)
        return drop_paths(handle) if handle else []


def copy_files(paths, destination, stop):
    destination = destination.resolve(strict=True)
    if not destination.is_dir():
        raise OSError("粘贴目标不是文件夹。")
    copied, errors = 0, []
    for path in dict.fromkeys(paths):
        if stop.is_set():
            break
        try:
            if not path.is_absolute():
                raise OSError("文件路径无效。")
            source = path.resolve(strict=True)
            directory = source.is_dir()
            if directory and destination.is_relative_to(source):
                raise OSError("不能将文件夹复制到自身或子文件夹。")
            for number in range(1, 10001):
                stem, suffix = (path.name, "") if directory else (path.stem, path.suffix)
                name = path.name if number == 1 else f"{stem} ({number}){suffix}"
                target = destination / name
                try:
                    if directory:
                        target.mkdir()
                    else:
                        output = target.open("xb")
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("找不到可用的文件名。")
            try:
                if directory:
                    def junctions(folder, names):
                        return [name for name in names
                                if getattr((Path(folder) / name).lstat(), "st_reparse_tag", 0)
                                == stat.IO_REPARSE_TAG_MOUNT_POINT]
                    shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True, ignore=junctions)
                else:
                    with output, source.open("rb") as stream:
                        shutil.copyfileobj(stream, output)
                    shutil.copystat(source, target)
            except OSError:
                if directory:
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
                raise
            copied += 1
        except OSError as error:
            errors.append(f"{path.name} · {error}")
    return copied, errors


class FileDropReceiver:
    """Receive Shell drops without running Tk callbacks in a native drop message."""
    message = 0x0233  # WM_DROPFILES
    subclass_id = 73

    def __init__(self, root, *regions):
        self.root, self.regions = root, regions
        self.windows = set()
        self.pending = SimpleQueue()
        if os.name == "nt":
            self.callback = win.CALLBACK(self.proc)
            self.register()
            root.bind("<Map>", self.mapped, add="+")

    def mapped(self, event):
        if event.widget is self.root:
            self.register()

    def register(self):
        handles = {self.root.winfo_id(), win.hwnd(self.root).value,
                   *(region.winfo_id() for region in self.regions)}
        for handle in handles - self.windows - {0, None}:
            if win.comctl.SetWindowSubclass(P(handle), self.callback, self.subclass_id, 0):
                win.shell.DragAcceptFiles(P(handle), True)
                self.windows.add(handle)

    def proc(self, hwnd, message, wparam, lparam, _uid, _ref):
        if message == self.message:
            drop = P(wparam)
            try:
                point = w.POINT()
                win.shell.DragQueryPoint(drop, c.byref(point))
                win.user.ClientToScreen(P(hwnd), c.byref(point))
                paths = drop_paths(drop)
                if paths:
                    self.pending.put((paths, point.x, point.y))
            finally:
                win.shell.DragFinish(drop)
            return 0
        if message == 0x0082:  # WM_NCDESTROY
            self.windows.discard(hwnd)
            win.comctl.RemoveWindowSubclass(hwnd, self.callback, self.subclass_id)
        return win.comctl.DefSubclassProc(hwnd, message, wparam, lparam)

    def drain(self, receive):
        while True:
            try:
                paths, x, y = self.pending.get_nowait()
            except Empty:
                return
            receive(paths, x, y)

    def close(self):
        for handle in self.windows.copy():
            win.shell.DragAcceptFiles(P(handle), False)
            win.comctl.RemoveWindowSubclass(P(handle), self.callback, self.subclass_id)
        self.windows.clear()


def documents_folder():
    if os.name == "nt":
        target = P()
        if win.shell.SHGetKnownFolderPath(win.guid("fdd39ad0-238f-46af-adb4-6c85480369c7"),
                                          0, None, c.byref(target)) == 0:
            try:
                return Path(c.wstring_at(target))
            finally:
                win.ole.CoTaskMemFree(target)
    return Path.home() / "Documents"


def recycle(path):
    """Recycle via IFileOperation. Never retry with a permanent delete."""
    if os.name != "nt":
        raise OSError("系统回收站不可用。")
    if win.kernel.GetDriveTypeW(path.anchor) != 3:
        raise OSError("当前存储位置不支持安全回收。")
    item, operation = P(), P()
    try:
        create = win.shell.SHCreateItemFromParsingName
        create.argtypes = [w.LPCWSTR, P, P, c.POINTER(P)]
        win.check(create(str(path), None, win.guid(SHELL_ITEM), c.byref(item)))
        win.check(win.ole.CoCreateInstance(win.guid("3ad05575-8857-4850-9277-11b85bdb8e09"), None, 1,
                                          win.guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"), c.byref(operation)))
        # RECYCLEONDELETE, early failure, no Shell dialogs or progress.
        win.check(win.method(operation, 5, w.DWORD)(operation, 0x80000 | 0x100000 | 0x400 | 0x10 | 4))
        win.check(win.method(operation, 18, P, P)(operation, item, None))
        win.check(win.method(operation, 21)(operation))
        aborted = w.BOOL()
        win.check(win.method(operation, 22, P)(operation, c.byref(aborted)))
        if aborted.value or path.exists():
            raise OSError("系统未能将副本移入回收站。")
    finally:
        for interface in (operation, item):
            if interface:
                win.method(interface, 2)(interface)
