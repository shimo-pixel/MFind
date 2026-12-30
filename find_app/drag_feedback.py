"""A pointer-following file badge and highlighted drop targets for Find."""
import ctypes
from ctypes import wintypes
import os
import tkinter as tk

from . import windows
from .desktop import shell_icon
from .views import ACCENT, FONT, INK, WHITE


class DragFeedback:
    def __init__(self, owner):
        self.owner = owner
        self.badge = self.handle = None
        self.target = self.hint = None

    def move(self, path, directory, x, y, scale, count=1):
        if self.badge is None:
            self.create_badge(path, directory, scale, count)
        self.position(x, y)

    def create_badge(self, path, directory, scale, count):
        badge = self.badge = tk.Toplevel(self.owner)
        badge.withdraw()
        badge.overrideredirect(True)
        badge.attributes("-topmost", True)
        badge.attributes("-alpha", 0.83)
        if os.name == "nt":
            badge.attributes("-disabled", True)
        badge.configure(bg="#eef5ff", highlightthickness=1, highlightbackground="#9cbfe8")
        icon = shell_icon(path.suffix, directory, size=round(22*scale))
        name = f"{count} 个文件" if count > 1 else path.name or str(path)
        if len(name) > 45:
            name = f"{name[:33]}…{name[-10:]}"
        badge.icon = icon
        tk.Label(badge, text=name, image=icon or "", compound="left", bg="#eef5ff", fg=INK,
                 padx=round(10*scale), pady=round(5*scale), font=FONT).pack()
        # Map out of the way before positioning the click-through surface.
        badge.geometry("+30000+30000")
        badge.update_idletasks()
        badge.deiconify()
        if os.name == "nt":
            self.handle = windows.hwnd(badge)
            user = windows.user
            user.GetWindowLongW.argtypes = (windows.P, ctypes.c_int)
            user.SetWindowLongW.argtypes = (windows.P, ctypes.c_int, ctypes.c_long)
            user.SetWindowPos.argtypes = (windows.P, windows.P, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, ctypes.c_int, wintypes.UINT)
            # Keep the badge out of hit testing and never activate it.
            style = user.GetWindowLongW(self.handle, -20)
            user.SetWindowLongW(self.handle, -20, style | 0x080000a0)

    def position(self, x, y):
        if self.handle:
            windows.user.SetWindowPos(self.handle, windows.P(-1), x+16, y+20, 0, 0, 0x0211)
        elif self.badge:
            self.badge.geometry(f"+{max(0,x+16)}+{max(0,y+20)}")

    def native_position(self):
        # OLE pumps its own loop. Only touch the native window from its callback.
        if self.handle:
            point = wintypes.POINT()
            if windows.user.GetCursorPos(ctypes.byref(point)):
                self.position(point.x, point.y)

    def mark(self, frame=None, label=""):
        if self.target is frame:
            return
        if self.hint is not None:
            self.hint.destroy()
            self.hint = None
        if self.target is not None:
            self.target.configure(highlightbackground=WHITE, highlightcolor=WHITE)
        self.target = frame
        if frame is not None:
            frame.configure(highlightbackground=ACCENT, highlightcolor=ACCENT)
            self.hint = tk.Label(frame, text=label, fg="#104a7a", bg="#dceeff", font=FONT, padx=8, pady=4)
            self.hint.place(relx=1, rely=1, x=-6, y=-6, anchor="se")

    def clear(self):
        self.mark()
        self.handle = None
        if self.badge is not None:
            self.badge.destroy()
            self.badge = None
