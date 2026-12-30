"""Modal preferences. Network probes and document previews run off the Tk thread."""
from .i18n import LANGUAGES, language, read_language, save_language, tr
import sqlite3
import tkinter as tk
from dataclasses import asdict, replace
from pathlib import Path
from tkinter import ttk, filedialog, messagebox

from .desktop import center
from .embedding import VL_MODEL
from .vision import Vision, GATEWAY, GATEWAY_MODELS, SONNET
from .media import is_image
from .ranking import MAX_GAP, MIN_COSINE, RERANK_PASSAGES
from .documents import ChunkPolicy, MODES, PARAMETERS, SUPPORTED, document_chunks
from .embedding import EmbeddingClient, EmbeddingError, Profile, RerankProfile, save_settings
from .staging import default_directory, validate_directory
from .toolbar import help_icon


VECTOR_GATE = ("召回门槛 = max(最低向量相似度, 本次最高向量相似度 − 向量最大分差)。",
               "Recall cutoff = max(minimum similarity, best similarity − score gap).")
RERANK_GATE = ("精排门槛 = max(最低精排分, 本次最高精排分 × 动态系数)。",
               "Rerank cutoff = max(minimum rerank score, best rerank score × relative factor).")
CHUNK_HELP = {
    "paragraphs": "连续多少个非空段落合为一块。块数约为 ⌈非空段落总数 ÷ 每块段落数⌉。",
    "characters": "每块最多字符数，最后一块可以更短。相邻块起点相差每块字符数，重叠为 0。",
    "window": "每个滑动窗口的字符数。步长 = 窗口字符数 − 重叠字符数。末块可以更短。",
    "overlap": "相邻窗口重复的字符数。步长 = 窗口字符数 − 重叠字符数。重叠须小于窗口。",
    "sentences": "连续多少句话合为一块。块数约为 ⌈总句数 ÷ 每块句子数⌉。",
    "depth": "目录式分块使用的最深标题层级。Markdown 或 Word 文件中，1 ≤ 标题级别 ≤ 设定值时开始新章节。",
    "maximum": "有标题的块最多可含的字符数。正文空间 = 每块最多字符数 − 标题前缀的字符数（含换行）。",
}


class Preferences:
    def __init__(self, app):
        self.app = app
        self.settings = app.settings
        self.index = app.index
        self.dialog = dialog = tk.Toplevel(app.root)
        dialog.withdraw()
        dialog.title(tr("MFind 设置"))
        dialog.resizable(False, False)
        self.tabs = ttk.Notebook(dialog)
        self.tabs.pack(padx=15, pady=(15, 0), fill="both", expand=True)
        self.buttons = []
        self.general()
        self.api_page()
        self.chunk_page()
        self.apps_page()
        self.vision_page()
        self.rerank_passages_page()
        footer = ttk.Frame(dialog, padding=15)
        footer.pack(fill="x")
        self.feedback = tk.StringVar()
        ttk.Label(footer, textvariable=self.feedback, style="Muted.TLabel", wraplength=375).pack(side="left")
        self.command(footer, tr("保存"), self.save).pack(side="right")
        ttk.Button(footer, text=tr("取消"), command=dialog.destroy).pack(side="right", padx=7)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        self.tabs.select(1)
        center(dialog, app.root)

    def page(self, title):
        frame = ttk.Frame(self.tabs, padding=(20, 14))
        self.tabs.add(frame, text="  " + title + "  ")
        frame.columnconfigure(1, weight=1)
        return frame

    def command(self, frame, text, handler):
        button = ttk.Button(frame, text=text, command=handler)
        self.buttons.append(button)
        return button

    def general(self):
        page = self.page(tr("常规"))
        ttk.Label(page, text=tr("浏览与预览"), style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.preview = tk.BooleanVar(value=self.app.preview_visible)
        ttk.Checkbutton(page, text=tr("显示右侧文件预览"), variable=self.preview).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=12)
        ttk.Label(page, text=tr("窗口大小、分栏宽度和上次浏览的目录会在关闭时保存。\n\n"
                  "单击文件或按右方向键展开右侧全文预览，双击或按 Enter 打开。\n在工具菜单中可修改快捷键及后台设置。",
                  "MFind remembers the window size, pane widths, and last folder.\n\n"
                  "Click a file or press Right for a preview. Double-click or press Enter to open it.\n"
                  "Use Tools to change shortcuts and background settings."), wraplength=530,
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Separator(page).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(14, 12))
        ttk.Label(page, text=tr("暂存文件夹"), style="Section.TLabel").grid(row=4, column=0, sticky="w")
        self.original_staging_directory = str(self.app.staging.directory)
        self.staging_directory = tk.StringVar(value=self.original_staging_directory)
        location = ttk.Frame(page)
        location.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 5))
        ttk.Entry(location, textvariable=self.staging_directory).pack(side="left", fill="x", expand=True)
        self.command(location, tr("浏览…"), self.choose_staging).pack(side="left", padx=8)
        ttk.Button(location, text=tr("恢复默认"), command=lambda: self.staging_directory.set(
            str(default_directory()))).pack(side="left")
        ttk.Label(page, text=tr("新暂存文件保存到这里，已有文件保留在原位置。"),
                  style="Muted.TLabel").grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Separator(page).grid(row=7, column=0, columnspan=2, sticky="ew", pady=(14, 12))
        ttk.Label(page, text=tr("界面语言", "Language")).grid(row=8, column=0, sticky="w", padx=(0, 10))
        self.language_picker = ttk.Combobox(page, values=list(LANGUAGES.values()), state="readonly")
        self.original_language = read_language(self.app.data)
        self.language_picker.current(list(LANGUAGES).index(self.original_language))
        self.language_picker.grid(row=8, column=1, sticky="w")
        ttk.Label(page, text=tr("重新启动 MFind 后生效。", "Applies after restarting MFind."),
                  style="Muted.TLabel").grid(row=9, column=1, sticky="w", pady=(4, 0))

    def choose_staging(self):
        current = Path(self.staging_directory.get())
        start = current if current.is_dir() else current.parent
        value = filedialog.askdirectory(parent=self.dialog, title=tr("选择暂存文件夹"),
                                        initialdir=start if start.is_dir() else Path.home())
        if value:
            self.staging_directory.set(value)

    def entry(self, page, row, name, value, secret=False, *, explanation=None):
        ttk.Label(page, text=name).grid(row=row, column=0, sticky="w", padx=(0, 20), pady=3)
        variable = tk.StringVar(value=str(value))
        if explanation is not None:
            line = ttk.Frame(page)
            line.grid(row=row, column=1, sticky="ew", pady=3)
            return variable, self.numeric_entry(line, variable, explanation)
        entry = ttk.Entry(page, width=52, textvariable=variable, show="*" if secret else "")
        entry.grid(row=row, column=1, sticky="ew", pady=3)
        return variable, entry

    def numeric_entry(self, parent, variable, explanation, *, state="normal"):
        entry = ttk.Entry(parent, width=10, textvariable=variable, state=state)
        entry.pack(side="left")
        help_icon(parent, explanation).pack(side="left", padx=(5, 0))
        return entry

    def api_page(self):
        page = self.page(tr("API 配置"))
        cfg = self.settings
        ttk.Label(page, text=tr("向量模型"), style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.command(page, tr("测试向量连接"), lambda: self.test(False)).grid(row=0, column=1, sticky="e")
        self.base, _ = self.entry(page, 1, tr("API 基础地址"), cfg.profile.base_url)
        ttk.Label(page, text=tr("模型名称")).grid(row=2, column=0, sticky="w")
        self.model = tk.StringVar(value=cfg.profile.model)
        model = ttk.Combobox(page, textvariable=self.model, values=(VL_MODEL, "text-embedding-v4"))
        model.grid(row=2, column=1, sticky="ew", pady=3)
        self.dims, _ = self.entry(page, 3, tr("向量维度"), cfg.profile.dimensions, explanation=
            "向量中的数值个数 D。模型需支持此维度，查询与文件的向量维度须一致。"
            "每条向量本体占 D × 4 字节，修改模型或维度后需生成对应的向量。")
        self.key, _ = self.entry(page, 4, "API Key", cfg.api_key, True)
        ttk.Label(page, text=tr("图片描述")).grid(row=5, column=0, sticky="w")
        caption = ttk.Frame(page)
        caption.grid(row=5, column=1, sticky="ew", pady=4)
        self.vision_label = tk.StringVar(value=cfg.vision.name)
        ttk.Label(caption, textvariable=self.vision_label, width=23).pack(side="left")
        self.command(caption, tr("配置图片理解…"), lambda: self.tabs.select(4)).pack(side="right")
        ttk.Label(page, text=tr("Rerank 精排"), style="Section.TLabel").grid(row=6, column=0, sticky="w")
        self.command(page, tr("测试精排连接"), lambda: self.test(True)).grid(row=6, column=1, sticky="e")
        ttk.Label(page, text=tr("接口类型")).grid(row=7, column=0, sticky="w")
        self.protocol = ttk.Combobox(page, values=("百炼原生", "通用 Rerank"), state="readonly")
        self.protocol.current(0 if cfg.rerank.protocol == "dashscope" else 1)
        self.protocol.grid(row=7, column=1, sticky="ew", pady=4)
        self.url, _ = self.entry(page, 8, tr("完整接口地址"), cfg.rerank.url)
        self.rmodel, _ = self.entry(page, 9, tr("精排模型"), cfg.rerank.model)
        self.share = tk.BooleanVar(value=cfg.rerank.share_key)
        ttk.Checkbutton(page, text=tr("复用同一服务的向量密钥"), variable=self.share,
                        command=self.key_state).grid(row=10, column=1, sticky="w", pady=4)
        self.second, self.second_entry = self.entry(page, 11, tr("精排 API Key"), cfg.rerank_key, True)
        self.key_state()
        self.base.trace_add("write", self.address_changed)
        self.url.trace_add("write", self.rerank_changed)
        self.protocol.bind("<<ComboboxSelected>>", self.rerank_changed)
        ttk.Separator(page).grid(row=12, column=0, columnspan=2, sticky="ew", pady=(8, 5))
        ttk.Label(page, text=tr("检索参数"), style="Section.TLabel").grid(row=13, column=0, sticky="w")

        def defaults():
            default = RerankProfile()
            self.min_score.set(str(default.min_score))
            self.relative_factor.set(str(default.relative_factor))
            self.candidate_count.set(str(default.candidate_count))
            self.min_cosine.set(str(MIN_COSINE))
            self.vector_gap.set(str(MAX_GAP))
        ttk.Button(page, text=tr("恢复默认"), command=defaults).grid(row=13, column=1, sticky="e")
        self.min_score, score = self.entry(page, 14, tr("最低精排分"), cfg.rerank.min_score, explanation=
            tr("允许显示的最低精排分，范围 0～1。原文完全匹配时会保留。\n",
               "Minimum rerank score (0–1). Exact matches are retained.\n") + tr(*RERANK_GATE))
        self.relative_factor = tk.StringVar(value=str(cfg.rerank.relative_factor))
        ttk.Label(score.master, text=tr("动态系数"), width=12).pack(side="left", padx=(16, 0))
        self.numeric_entry(score.master, self.relative_factor,
                           tr("将最高精排分换算成相对门槛的比例，范围 0～1。系数越大，过滤越严格。\n",
                              "A higher factor (0–1) makes filtering stricter.\n") + tr(*RERANK_GATE))

        self.min_cosine, cosine = self.entry(page, 15, tr("最低向量相似度"), cfg.min_cosine, explanation=
            tr("向量召回的最低允许分数，范围 0～1。文件的向量分取块相似度的最大值。\n",
               "Minimum similarity (0–1). A file uses the score of its most similar chunk.\n") + tr(*VECTOR_GATE))
        self.vector_gap = tk.StringVar(value=str(cfg.vector_gap))
        ttk.Label(cosine.master, text=tr("向量最大分差"), width=12).pack(side="left", padx=(16, 0))
        self.numeric_entry(cosine.master, self.vector_gap, tr(
            "候选文件可以比本次最高向量分低多少，范围 0～1。值越大，召回越宽松。\n",
            "Maximum difference from the best score (0–1). A larger gap broadens recall.\n") + tr(*VECTOR_GATE) + tr(
            "\n预览块门槛 = max(最低向量相似度, 该文件最高向量分 − 向量最大分差)。",
            "\nPreview cutoff = max(minimum similarity, best score in this file − score gap)."))

        self.candidate_count, _ = self.entry(page, 16, tr("候选文件数"), cfg.rerank.candidate_count, explanation=
            tr("融合关键词与向量结果后，取前 N 个文件送去精排。每路召回上限 = max(100, N)。"
               "增大 N 可能增加输入量、费用和等待时间。",
               "Rerank the first N files after merging keyword and vector results. "
               "Each retrieval route can return up to max(100, N) candidates."))
        ttk.Label(page, text=tr("百炼地址可留空，通用接口请填完整 HTTPS 地址。"
                  "各分块方式发送的精排段数可在「精排片段」中分别设置。",
                  "You may leave a DashScope endpoint blank. For compatible rerank providers, enter the full HTTPS URL. "
                  "Use Rerank passages to set passage limits by chunking method."),
                  wraplength=530, style="Muted.TLabel").grid(row=17, column=0, columnspan=2,
                                                            sticky="w", pady=(8, 0))

    def rerank_passages_page(self):
        page = self.page(tr("精排片段"))
        heading = ttk.Frame(page)
        heading.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(heading, text=tr("每个候选文件最多发送的段数"), style="Section.TLabel").pack(side="left")
        ttk.Button(heading, text=tr("恢复默认"), command=self.reset_passage_limits).pack(side="right")
        self.passage_limits = {}
        for row, (mode, label) in enumerate(MODES.items(), 1):
            whole = mode == "whole"
            explanation = (tr("完整正文作为 1 份输入直接发送。精排接口拒绝超长输入时显示错误。",
                              "Sends the entire document once. The preview reports a provider input limit error.")
                           if whole else tr(f"使用{label}索引的文件。发送段数 = min(设定值, 可用去重片段数)。"
                                             "该文件的精排分取所有发送片段的最高分。",
                                             "Passages sent = min(limit, available unique passages). "
                                             "The file's rerank score is the highest score of the passages sent."))
            value = 1 if whole else self.settings.rerank.passage_limit(mode)
            variable, entry = self.entry(page, row, tr(label), value, explanation=explanation)
            if whole:
                entry.configure(state="readonly")
                entry._variable = variable
            else:
                self.passage_limits[mode] = variable

    def reset_passage_limits(self):
        for value in self.passage_limits.values():
            value.set(str(RERANK_PASSAGES))

    def key_state(self):
        self.second_entry.configure(state="disabled" if self.share.get() else "normal")

    def address_changed(self, *_):
        self.key.set("")
        if not self.url.get().strip():
            self.second.set("")

    def rerank_changed(self, *_):
        self.second.set("")
        self.share.set(not self.url.get().strip() and self.protocol.current() == 0)
        self.key_state()

    def config(self, embedding_only=False):
        profile = Profile(self.base.get().strip().rstrip("/"), self.model.get().strip(), int(self.dims.get()))
        key = self.key.get().strip()
        if embedding_only:
            return replace(self.settings, profile=profile, api_key=key)
        try:
            minimum = float(self.min_score.get())
            factor = float(self.relative_factor.get())
        except ValueError as exc:
            raise ValueError("最低精排分和动态系数须为 0 到 1 之间的数值。") from exc
        try:
            candidate_count = int(self.candidate_count.get())
        except ValueError as exc:
            raise ValueError("精排候选文件数须为正整数。") from exc
        try:
            min_cosine = float(self.min_cosine.get())
        except ValueError as exc:
            raise ValueError("最低向量相似度须为 0 到 1 之间的数值。") from exc
        try:
            vector_gap = float(self.vector_gap.get())
        except ValueError as exc:
            raise ValueError("向量最大分差须为 0 到 1 之间的数值。") from exc
        try:
            limits = {mode: int(variable.get()) for mode, variable in self.passage_limits.items()}
        except ValueError as exc:
            raise ValueError("各分块方式的精排段数须为正整数。") from exc
        limits = {mode: count for mode, count in limits.items() if count != RERANK_PASSAGES}
        rerank = RerankProfile(("dashscope", "generic")[self.protocol.current()], self.url.get().strip(),
                               self.rmodel.get().strip(), self.share.get(), minimum, factor,
                               candidate_count=candidate_count, passage_limits=limits)
        second = "" if self.share.get() else self.second.get().strip()
        if any(not 33 <= ord(char) <= 126 for char in key + second):
            raise ValueError("API Key 含无效字符。")
        if rerank.url and rerank.share_key and not rerank.same_service(profile):
            raise ValueError("跨服务精排请取消复用，并填写独立密钥。")
        return replace(self.settings, profile=profile, api_key=key, rerank=rerank, rerank_key=second,
                       min_cosine=min_cosine, vector_gap=vector_gap)

    def run(self, job, done, label):
        for button in self.buttons:
            button.configure(state="disabled")
        self.feedback.set(label)
        task = self.app.worker.submit(job)

        def check():
            if not task.done():
                self.dialog.after(60, check)
                return
            for button in self.buttons:
                button.configure(state="normal")
            self.feedback.set("")
            try:
                done(task.result())
            except Exception as exc:
                messagebox.showerror(tr("操作失败"), str(exc), parent=self.dialog)

        self.dialog.after(60, check)

    def vision_page(self):
        page = self.page(tr("图片理解"))
        self.profiles = list(self.settings.visions)
        self.vision_index = 0
        ttk.Label(page, text=tr("当前配置")).grid(row=0, column=0, sticky="w")
        row = ttk.Frame(page)
        row.grid(row=0, column=1, sticky="ew", pady=8)
        self.vision_choice = ttk.Combobox(row, state="readonly", width=20)
        self.vision_choice.pack(side="left", fill="x", expand=True)
        self.vision_choice.bind("<<ComboboxSelected>>", self.pick_vision)
        self.command(row, tr("新增"), self.add_vision).pack(side="left", padx=4)
        self.command(row, tr("删除"), self.delete_vision).pack(side="left")
        self.vname, _ = self.entry(page, 1, tr("配置名称"), "")
        self.vurl, _ = self.entry(page, 2, tr("API 基础地址"), "")
        ttk.Label(page, text="模型 ID").grid(row=3, column=0, sticky="w")
        self.vmodel = tk.StringVar()
        self.model_picker = ttk.Combobox(page, textvariable=self.vmodel)
        self.model_picker.grid(row=3, column=1, sticky="ew", pady=3)
        self.model_picker.bind("<<ComboboxSelected>>", self.pick_model)
        self.vkey, _ = self.entry(page, 4, tr("独立 API Key"), "", True)
        def change_url(*_):
            self.vkey.set("")
            url = self.vurl.get().strip().rstrip("/")
            models = GATEWAY_MODELS if url in (GATEWAY, GATEWAY + "/chat/completions") else ()
            if url == "https://api.deepseek.com":
                models = ("deepseek-flash",)
            self.model_picker.configure(values=models)
        self.vurl.trace_add("write", change_url)
        ttk.Label(page, text=tr("接口协议")).grid(row=5, column=0, sticky="w")
        self.vprotocol = ttk.Combobox(page, values=("OpenAI Chat Completions", "Anthropic Messages"),
                                      state="readonly")
        self.vprotocol.grid(row=5, column=1, sticky="ew", pady=5)
        self.command(page, tr("测试图片理解"), self.test_caption).grid(row=6, column=1, sticky="e", pady=8)
        ttk.Label(page, text="保存后使用当前配置。图片理解直接连接所选服务，密钥独立保存。更换地址后需重填密钥。"
                  "测试仅发送内置示例图，可能计费。图片描述会区分可见动作、明确标注的人物及有依据的寓意。\n\n"
                  "Better Gate 的 GPT 模型请选择 OpenAI 协议。模型 ID 也可手动输入。切换配置后更新索引即可重新生成图片描述，"
                  "不会更改文档向量和精排服务。", wraplength=510, style="Muted.TLabel").grid(
                      row=7, column=0, columnspan=2, sticky="w", pady=8)
        self.load_vision(0)

    def pick_model(self, _event=None):
        model = self.vmodel.get()
        if model in GATEWAY_MODELS:
            if model != SONNET:
                self.vprotocol.current(0)
            if self.vname.get() in ("Sonnet 5.6", *GATEWAY_MODELS):
                self.vname.set("Sonnet 5.6" if model == SONNET else model)

    def load_vision(self, i):
        self.vision_index = i
        v = self.profiles[i]
        self.vision_choice.configure(values=[item.name for item in self.profiles])
        self.vision_choice.current(i)
        self.vname.set(v.name)
        self.vurl.set(v.url)
        self.vmodel.set(v.model)
        self.vkey.set(v.key)
        self.vprotocol.current(0 if v.protocol == "openai" else 1)
        self.vision_label.set(v.name)

    def keep_vision(self):
        v = Vision(self.vname.get().strip(), self.vurl.get().strip().rstrip("/"),
                   self.vmodel.get().strip(), ("openai","anthropic")[self.vprotocol.current()],
                   self.vkey.get().strip())
        if any(item.name == v.name for i,item in enumerate(self.profiles) if i != self.vision_index):
            raise ValueError("图片理解配置名称重复。")
        self.profiles[self.vision_index] = v
        return v

    def pick_vision(self, _event=None):
        i = self.vision_choice.current()
        try:
            self.keep_vision()
            self.load_vision(i)
        except ValueError as exc:
            self.vision_choice.current(self.vision_index)
            messagebox.showerror("图片理解配置", str(exc), parent=self.dialog)

    def add_vision(self):
        try:
            self.keep_vision()
        except ValueError as exc:
            messagebox.showerror("图片理解配置", str(exc), parent=self.dialog)
            return
        n = 1
        while any(v.name == f"自定义 {n}" for v in self.profiles):
            n += 1
        self.profiles.append(Vision(f"自定义 {n}", "https://example.invalid/v1", "model"))
        self.load_vision(len(self.profiles)-1)
        self.vurl.set("")
        self.vmodel.set("")

    def delete_vision(self):
        if len(self.profiles) == 1:
            messagebox.showinfo(tr("图片理解"), "请至少保留一项配置。", parent=self.dialog)
            return
        if self.vkey.get() and not messagebox.askokcancel(tr("删除配置"), "同时删除该配置的密钥？", parent=self.dialog):
            return
        self.profiles.pop(self.vision_index)
        self.load_vision(0)

    def test_caption(self):
        try:
            config = self.keep_vision()
            if not config.key:
                raise ValueError("请填写当前图片理解服务的 API Key。")
        except ValueError as exc:
            messagebox.showerror("配置有误", str(exc), parent=self.dialog)
            return
        def job():
            from base64 import b64encode
            from io import BytesIO
            from threading import Event
            from PIL import Image, ImageDraw
            buf = BytesIO()
            image = Image.new("RGB", (480, 280), "white")
            draw = ImageDraw.Draw(image)
            draw.text((240, 56), "I'M FINE", fill="#222222", anchor="mm", font_size=44)
            draw.rounded_rectangle((90, 120, 380, 220), radius=10, outline="#222222", width=7)
            draw.rectangle((380, 148, 396, 192), fill="#222222")
            draw.rectangle((103, 133, 119, 207), fill="#da2727")
            image.save(buf, "JPEG", quality=94)
            sample = "data:image/jpeg;base64," + b64encode(buf.getvalue()).decode("ascii")
            text = config.describe([{"image": sample}], Event())
            return text
        def done(text):
            self.feedback.set("图片理解测试完成")
            messagebox.showinfo("示例图 · 低电量与 I'M FINE", text, parent=self.dialog)
        self.run(job, done, "正在直连测试图片理解…")

    def test(self, rerank):
        try:
            cfg = self.config(not rerank)
            if not (cfg.rerank_key if rerank and not cfg.rerank.share_key else cfg.api_key):
                raise ValueError("请填写对应的 API Key。")
        except ValueError as exc:
            messagebox.showerror("配置有误", str(exc), parent=self.dialog)
            return

        def job():
            with EmbeddingClient(cfg.profile, cfg.api_key, cfg.rerank, cfg.rerank_key) as api:
                if rerank:
                    api.rerank("文件检索", ["文件检索", "会议纪要"])
                    return "精排接口连接成功"
                api.embed(["文件检索"], attempts=1, timeout=6)
                return "向量接口连接成功"

        self.run(job, self.feedback.set, "正在使用示例文字测试连接…")

    def chunk_page(self):
        page = self.page(tr("文档分块"))
        if not self.index:
            ttk.Label(page, text="请先在主窗口选择要设置的目录。").grid(row=0, column=0)
            return
        policy, own = self.index.policy()
        self.original = policy if own else None
        self.inherit = tk.BooleanVar(value=not own)
        ttk.Label(page, text=tr("当前目录"), style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(page, text=str(self.index.directory), wraplength=415).grid(row=0, column=1, sticky="w")
        ttk.Checkbutton(page, text=tr("继承上级目录的策略（没有上级配置时，每个段落一块）"),
                        variable=self.inherit, command=self.refresh_policy).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=12)
        self.mode = ttk.Combobox(page, values=[tr(label) for label in MODES.values()], state="readonly")
        self.mode.current(list(MODES).index(policy.mode))
        self.mode.grid(row=2, column=1, sticky="ew", pady=6)
        self.mode.bind("<<ComboboxSelected>>", self.mode_changed)
        ttk.Label(page, text=tr("分块方式")).grid(row=2, column=0, sticky="w")
        self.params = ttk.Frame(page)
        self.params.grid(row=3, column=0, columnspan=2, sticky="ew", pady=6)
        self.params.columnconfigure(1, weight=1)
        values = asdict(policy)
        if not own:
            for key, value in self.settings.chunk_defaults.items():
                if key in values and key != "mode" and key not in dict(PARAMETERS[policy.mode]):
                    values[key] = value
        self.fields = {name: tk.StringVar(value=str(v)) for name, v in values.items() if name != "mode"}
        self.inherited = self.index.inherited_policy()
        self.refresh_policy()
        self.command(page, tr("选择本地文件预览分块…"), self.preview_chunks).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(10, 5))
        self.sample = tk.Text(page, width=52, height=9, wrap="char", font=("Microsoft YaHei UI", 9),
                              relief="solid", bd=1, state="disabled", padx=8, pady=6)
        self.sample.grid(row=5, column=0, columnspan=2, sticky="ew")
        scroll = ttk.Scrollbar(page, command=self.sample.yview)
        scroll.grid(row=5, column=2, sticky="ns")
        self.sample.configure(yscrollcommand=scroll.set)
        ttk.Label(page, text="预览仅读取本地文件。新策略会在下次更新索引时应用，子目录的独立配置会保留。",
                  wraplength=520, style="Muted.TLabel").grid(row=6, column=0, columnspan=2, pady=8, sticky="w")

    def mode_changed(self, *_):
        self.inherit.set(False)
        self.refresh_policy()

    def refresh_policy(self):
        inherited = self.inherit.get()
        if inherited:
            self.mode.current(list(MODES).index(self.inherited.mode))
        for child in self.params.winfo_children():
            child.destroy()
        mode = list(MODES)[self.mode.current()]
        if mode == "whole":
            ttk.Label(self.params, text="向量模型一次接收全文并生成一个向量。模型拒绝超长输入时会提示失败的文件。",
                      wraplength=480, style="Muted.TLabel").grid(row=0, columnspan=2, sticky="w")
        for i, (name, label) in enumerate(PARAMETERS[mode]):
            ttk.Label(self.params, text=tr(label), width=23).grid(row=i, column=0, sticky="w")
            var = tk.StringVar(value=str(getattr(self.inherited, name))) if inherited else self.fields[name]
            line = ttk.Frame(self.params)
            line.grid(row=i, column=1, sticky="w", pady=3)
            entry = self.numeric_entry(line, var, CHUNK_HELP[name], state="readonly" if inherited else "normal")
            if inherited:
                entry._variable = var

    def policy(self):
        if self.inherit.get():
            return None
        if list(MODES)[self.mode.current()] == "whole":
            return ChunkPolicy(mode="whole")
        return ChunkPolicy(mode=list(MODES)[self.mode.current()],
                           **{k: int(v.get()) for k, v in self.fields.items()})

    def preview_chunks(self):
        try:
            rule = self.policy() or self.inherited
        except ValueError as exc:
            messagebox.showerror("分块参数有误", str(exc), parent=self.dialog)
            return
        name = filedialog.askopenfilename(parent=self.dialog, title="选择预览文件")
        if not name:
            return
        path = Path(name)
        if path.suffix.lower() not in SUPPORTED:
            messagebox.showerror("无法预览", "不支持此文件类型。", parent=self.dialog)
            return

        def job():
            if is_image(path):
                return "图片先生成一份文字描述，再向量化。动画最多抽取 4 帧。"
            blocks = []
            count = 0
            for count, text in enumerate(document_chunks(path, rule), 1):
                if count <= 100:
                    block = text[:3000] + ("…" if len(text) > 3000 else "")
                    blocks.append(f"第 {count} 块    {len(text):,} 字符\n{block}")
            return f"共 {count:,} 块（最多展示前 100 块，每块前 3000 字）\n\n" + "\n\n".join(blocks)

        def done(text):
            self.sample.configure(state="normal")
            self.sample.delete("1.0", "end")
            self.sample.insert("1.0", text)
            self.sample.configure(state="disabled")

        self.run(job, done, "正在本地分块…")

    def apps_page(self):
        page = self.page(tr("打开方式"))
        self.apps = dict(self.settings.applications)
        ttk.Label(page, text=tr("文件关联"), style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(page, text="重置后，下次打开该类型文件时会重新询问。仅影响 MFind。",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=8)
        self.listbox = tk.Listbox(page, width=54, height=12, relief="solid", bd=1, font=("Microsoft YaHei UI", 10))
        self.listbox.grid(row=2, column=0, columnspan=2, sticky="ew")
        for suffix, target in sorted(self.apps.items()):
            name = {"system":"系统默认应用", "notepad":"记事本"}.get(target, target)
            self.listbox.insert("end", f"{suffix}      {name}")

        def reset():
            for i in reversed(self.listbox.curselection()):
                del self.apps[sorted(self.apps)[i]]
                self.listbox.delete(i)

        ttk.Button(page, text=tr("重置所选关联"), command=reset).grid(row=3, column=0, sticky="w", pady=10)

    def save(self):
        try:
            settings = self.config()
            staging_directory = self.staging_directory.get().strip()
            if staging_directory != self.original_staging_directory:
                target = validate_directory(staging_directory)
                settings.options = settings.options.copy()
                if target == default_directory():
                    settings.options.pop("staging_directory", None)
                else:
                    settings.options["staging_directory"] = str(target)
            self.keep_vision()
            i = self.vision_index
            settings.visions = tuple([self.profiles[i], *self.profiles[:i], *self.profiles[i+1:]])
            if settings.authorization != self.settings.authorization:
                settings.options = {k:v for k,v in settings.options.items() if k != "authorized"}
            settings.applications = self.apps
            changed = False
            if self.index:
                rule = self.policy()
                changed = rule != self.original
                if changed:
                    count = self.index.affected(rule)
                    if count and not messagebox.askokcancel("确认更改分块策略",
                            f"{self.index.directory}\n\n下次更新将重新分块 {count:,} 个文件。"
                            "已匹配的向量会复用，新内容可能产生费用。", parent=self.dialog):
                        return
                    if rule:
                        settings.chunk_defaults = asdict(rule)
                    self.index.set_policy(rule)
            try:
                if self.app.app:
                    self.app.app.settings_changed(settings)
                else:
                    save_settings(self.app.data, settings)
                chosen_language = list(LANGUAGES)[self.language_picker.current()]
                if chosen_language != self.original_language:
                    save_language(self.app.data, chosen_language)
            except Exception:
                if changed:
                    self.index.set_policy(self.original)
                raise
        except (ValueError, OSError, sqlite3.Error, EmbeddingError) as exc:
            messagebox.showerror(tr("无法保存设置"), tr(str(exc)), parent=self.dialog)
            return
        self.app.settings = settings
        if self.preview.get() != self.app.preview_visible:
            self.app.toggle_preview()
        if self.index and not self.app.app:
            if not settings.same_scoring_service(self.settings):
                self.index.rerank_cache.clear()
            if settings.profile != self.settings.profile or settings.api_key != self.settings.api_key:
                self.index.queries.clear()
                self.index.snapshot_key = self.index.snapshot = None
                self.app.has_vectors = self.index.has_vectors(settings.profile)
                self.app.reset_results()
        self.dialog.destroy()
        message = "设置已保存。"
        if settings.vision != self.settings.vision:
            message = "图片理解配置已保存，更新索引后生效。" if settings.vision.key else "未填写图片理解密钥，暂不生成新图片描述。"
        elif changed:
            message = "分块设置已保存，更新索引后生效。"
        elif settings.same_scoring_service(self.settings) and (
                settings.rerank != self.settings.rerank or settings.min_cosine != self.settings.min_cosine
                or settings.vector_gap != self.settings.vector_gap):
            message = "检索参数已保存，下次搜索生效，无需更新索引。"
        if chosen_language != language():
            message = tr("语言已保存，请退出并重新启动 MFind。", "Language saved. Exit and restart MFind to apply.")
        self.app.status.set(tr(message))
