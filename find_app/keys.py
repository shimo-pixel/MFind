"""Shared grammar for menu accelerators, Tk bindings and Windows hotkeys."""
import re

COMMANDS = {
    "wake": ("全局唤起", "Ctrl+F1"), "new": ("新建窗口", "Ctrl+N"),
    "search": ("聚焦搜索框", "Ctrl+F"), "clear": ("清空搜索", "Esc"),
    "address": ("聚焦地址栏", "Ctrl+L"), "update": ("更新当前目录", "F5"),
    "tree": ("显示搜索目录", "Ctrl+B"), "preview": ("显示文件预览", "Alt+P"),
    "pin": ("临时置顶 / 取消", "Ctrl+D"), "pin_permanent": ("永久置顶 / 取消", "Ctrl+Shift+D"), "export": ("导出搜索结果", "Ctrl+E"),
    "settings": ("设置", "Ctrl+,"), "close": ("关闭窗口", "Ctrl+W"),
    "mode": ("切换检索模式", "Shift+Tab"), "quit": ("退出", "Ctrl+Q"),
}
DEFAULTS = {k: v[1] for k, v in COMMANDS.items()}
MODIFIERS = {"Ctrl": ("Control", 2), "Alt": ("Alt", 1), "Shift": ("Shift", 4)}


def configured(options):
    saved = options.get("keys", {})
    keys = {**DEFAULTS, **saved}
    if "pin_permanent" not in saved and keys["pin_permanent"] in saved.values():
        keys["pin_permanent"] = ""
    return keys


def parse(value):
    parts = value.split("+")
    mods, key = set(parts[:-1]), parts[-1]
    if not mods.issubset(MODIFIERS) or len(mods) != len(parts)-1:
        raise ValueError(f"修饰键无效：{value}")
    if not re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])|Esc|Tab|[A-Z0-9,]", key):
        raise ValueError("支持字母、数字、逗号、Esc、Tab 和 F1 至 F24。")
    if key == "Tab" and not mods:
        raise ValueError("Tab 需搭配修饰键。")
    if len(key) == 1 and not mods.intersection({'Ctrl', 'Alt'}):
        raise ValueError("普通字符需搭配 Ctrl 或 Alt。")
    sym = {",": "comma", "Esc": "Escape"}.get(key, key.lower() if len(key)==1 and 'Shift' not in mods else key)
    if key.startswith("F") and len(key)>1:
        vk = 111 + int(key[1:])
    else:
        vk = {",": 188, "Esc": 27, "Tab": 9}.get(key, ord(key[0]))
    tk = "<" + "".join(name+'-' for k,(name,_) in MODIFIERS.items() if k in mods) + sym + ">"
    return tk, sum(MODIFIERS[k][1] for k in mods), vk


def validate(keys):
    seen = set()
    for value in keys.values():
        if value:
            seq, mods, vk = parse(value)
            if (mods, vk) in seen:
                raise ValueError(f"快捷键重复：{value}")
            seen.add((mods, vk))
