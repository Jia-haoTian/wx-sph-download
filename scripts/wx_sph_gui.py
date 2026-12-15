# -*- coding: utf-8 -*-
"""Wx视频号下载的 Windows 桌面界面。

下载仍走 wx_sph_download.download_urls，不另写一套请求逻辑。
设置环境变量 WX_SPH_GUI_EXIT=1 时，窗口创建后立即退出，便于检查界面能否启动。
"""

from __future__ import annotations

import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wx_sph_download as core

_BROWSER_UI = (
    ("自动", "auto"),
    ("Chrome", "chrome"),
    ("Edge", "edge"),
    ("Firefox", "firefox"),
)

_BROWSER_HOVER_TIP = "这里的浏览器只用来打开元宝网页，让网页生成访客签名。不需要登录，选 Chrome、Edge 或 Firefox 都可以，下载结果一样。自动会按 Chrome、Edge、Firefox 的顺序选用本机已安装的程序。"


class _HoverTip:
    """进入控件时显示提示，离开时销毁。"""

    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    def show(self, _event=None):
        if self.tip is not None:
            return
        try:
            if not self.widget.winfo_exists():
                return
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            try:
                tip.attributes("-topmost", True)
            except tk.TclError:
                pass
            label = tk.Label(
                tip,
                text=self.text,
                justify=tk.LEFT,
                background="#ffffe0",
                foreground="#000000",
                relief=tk.SOLID,
                borderwidth=1,
                wraplength=420,
                font=("Microsoft YaHei UI", 9),
                padx=8,
                pady=6,
            )
            label.pack()
            tip.update_idletasks()
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            tip.wm_geometry(f"+{x}+{y}")
            self.tip = tip
        except tk.TclError:
            self.hide()

    def hide(self, _event=None):
        tip = self.tip
        self.tip = None
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass


class DownloaderApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Wx视频号下载（免登录）")
        self.root.minsize(900, 560)
        self.root.geometry("1100x720")
        self.root.resizable(True, True)
        self.stop_event = threading.Event()
        self.running = False
        self.link_rows = []
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._sync_browser_path()
        self.log("免登录：使用访客会话。")
        detected_kind, detected_path = core.detect_browser(self._browser_kind())
        if detected_path:
            self.log(f"已检测到浏览器：{core.browser_label(detected_kind)}，路径：{detected_path}")
        else:
            self.log("未检测到 Chrome、Edge 或 Firefox。可手动选择可执行文件。")

    def _build(self):
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=0)
        self.root.rowconfigure(1, weight=1, minsize=400)

        top = ttk.Frame(self.root, padding=(12, 10, 12, 8))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="视频号链接（一行一条，免登录）").grid(row=0, column=0, columnspan=3, sticky="w")
        url_box = ttk.Frame(top)
        url_box.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 8))
        url_box.columnconfigure(0, weight=1)
        self.urls = tk.Text(url_box, height=4, wrap="word", undo=True, font=("Microsoft YaHei UI", 10))
        url_scroll = ttk.Scrollbar(url_box, command=self.urls.yview)
        self.urls.configure(yscrollcommand=url_scroll.set)
        self.urls.grid(row=0, column=0, sticky="ew")
        url_scroll.grid(row=0, column=1, sticky="ns")

        ttk.Label(top, text="存储位置").grid(row=2, column=0, sticky="w", pady=3)
        self.out_var = tk.StringVar(value=core.load_output_dir())
        ttk.Entry(top, textvariable=self.out_var).grid(row=2, column=1, sticky="ew", padx=8)
        ttk.Button(top, text="浏览", command=self.browse_out).grid(row=2, column=2, sticky="e")

        ttk.Label(top, text="同名文件").grid(row=3, column=0, sticky="w", pady=3)
        conflict = ttk.Frame(top)
        conflict.grid(row=3, column=1, columnspan=2, sticky="w", padx=8)
        self.conflict = tk.StringVar(value="skip")
        for text, value in (("跳过", "skip"), ("覆盖", "overwrite"), ("自动加序号", "rename")):
            ttk.Radiobutton(conflict, text=text, value=value, variable=self.conflict).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(top, text="画质").grid(row=4, column=0, sticky="w", pady=3)
        quality = ttk.Frame(top)
        quality.grid(row=4, column=1, columnspan=2, sticky="w", padx=8)
        self.quality = tk.StringVar(value="h264")
        ttk.Radiobutton(quality, text="H.264", value="h264", variable=self.quality).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Radiobutton(quality, text="H.265", value="h265", variable=self.quality).pack(side=tk.LEFT)

        browser_label = ttk.Label(top, text="浏览器")
        browser_label.grid(row=5, column=0, sticky="w", pady=3)
        self.browser_var = tk.StringVar(value="自动")
        self.browser_box = ttk.Combobox(
            top,
            textvariable=self.browser_var,
            values=[text for text, _kind in _BROWSER_UI],
            state="readonly",
            width=16,
        )
        self.browser_box.grid(row=5, column=1, sticky="w", padx=8)
        self.browser_box.bind("<<ComboboxSelected>>", self._sync_browser_path)
        self._hover_tips = (
            _HoverTip(browser_label, _BROWSER_HOVER_TIP),
            _HoverTip(self.browser_box, _BROWSER_HOVER_TIP),
        )

        ttk.Label(top, text="浏览器路径").grid(row=6, column=0, sticky="w", pady=3)
        self.path_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.path_var).grid(row=6, column=1, sticky="ew", padx=8)
        ttk.Button(top, text="浏览", command=self.browse_browser).grid(row=6, column=2, sticky="e")

        buttons = ttk.Frame(top)
        buttons.grid(row=7, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.start_btn = ttk.Button(buttons, text="开始下载", command=self.start)
        self.fetch_btn = ttk.Button(buttons, text="获取地址", command=self.fetch_links)
        self.export_btn = ttk.Button(buttons, text="导出地址", command=self.export_links, state="disabled")
        self.stop_btn = ttk.Button(buttons, text="停止", command=self.stop, state="disabled")
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.fetch_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.export_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(buttons, text="打开存储目录", command=self.open_out).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(buttons, text="清空日志", command=self.clear_log).pack(side=tk.LEFT)

        log_wrap = ttk.Frame(self.root, padding=(12, 0, 12, 12))
        log_wrap.grid(row=1, column=0, sticky="nsew")
        log_wrap.rowconfigure(1, weight=1)
        log_wrap.columnconfigure(0, weight=1)
        ttk.Separator(log_wrap, orient=tk.HORIZONTAL).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        log_body = ttk.Frame(log_wrap)
        log_body.grid(row=1, column=0, sticky="nsew")
        log_body.rowconfigure(0, weight=1)
        log_body.columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_body,
            height=16,
            wrap="char",
            font=("Microsoft YaHei UI", 10),
            relief=tk.FLAT,
            borderwidth=1,
        )
        log_scroll = ttk.Scrollbar(log_body, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.bind("<Key>", self._keep_readonly)
        self.log_text.bind("<<Paste>>", lambda _event: "break")
        self.log_text.bind("<<Cut>>", lambda _event: "break")

    def _keep_readonly(self, event):
        ctrl = (event.state & 0x4) != 0
        if ctrl and event.keysym.lower() in {"c", "a"}:
            return None
        if event.keysym in {
            "Left", "Right", "Up", "Down", "Home", "End",
            "Prior", "Next", "Shift_L", "Shift_R", "Control_L", "Control_R",
        }:
            return None
        return "break"

    def log(self, message):
        text = str(message)

        def append():
            if not self.root.winfo_exists():
                return
            self.log_text.insert("end", text + "\n")
            self.log_text.see("end")

        try:
            self.root.after(0, append)
        except tk.TclError:
            pass

    def browse_out(self):
        current = self.out_var.get().strip()
        initial = current if os.path.isdir(current) else core.DEFAULT_OUT
        chosen = filedialog.askdirectory(title="选择存储位置", initialdir=initial)
        if chosen:
            self.out_var.set(chosen)
            core.save_output_dir(chosen)

    def _browser_kind(self):
        label = self.browser_var.get()
        for text, kind in _BROWSER_UI:
            if text == label:
                return kind
        return "auto"

    def _sync_browser_path(self, _event=None):
        _kind, path = core.detect_browser(self._browser_kind())
        self.path_var.set(path or "")

    def browse_browser(self):
        current = self.path_var.get().strip()
        folder = os.path.dirname(current) if current else ""
        initial = folder if folder and os.path.isdir(folder) else os.environ.get("PROGRAMFILES", "C:\\")
        chosen = filedialog.askopenfilename(
            title="选择浏览器程序",
            initialdir=initial,
            filetypes=[("浏览器", "*.exe"), ("所有文件", "*.*")],
        )
        if chosen:
            self.path_var.set(chosen)

    def open_out(self):
        path = self.out_var.get().strip() or core.DEFAULT_OUT
        try:
            os.makedirs(path, exist_ok=True)
            os.startfile(path)
        except OSError as exc:
            self.log(f"无法打开存储目录：{exc.strerror or exc.__class__.__name__}")

    def clear_log(self):
        self.log_text.delete("1.0", "end")

    def _input_urls(self):
        urls = []
        for line in self.urls.get("1.0", "end").splitlines():
            text = line.strip()
            if text and not text.startswith("#"):
                urls.append(text)
        return urls

    def _begin_task(self):
        if self.running:
            return None
        urls = self._input_urls()
        if not urls:
            self.log("请先输入视频号链接，一行一条。")
            return None
        browser_path = self.path_var.get().strip()
        if browser_path and not os.path.isfile(browser_path):
            self.log("浏览器路径不存在，请重新选择可执行文件。")
            return None
        self.stop_event.clear()
        self.running = True
        self.start_btn.configure(state="disabled")
        self.fetch_btn.configure(state="disabled")
        self.export_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        return urls, browser_path

    def _restore_buttons(self):
        self.running = False
        if not self.root.winfo_exists():
            return
        self.start_btn.configure(state="normal")
        self.fetch_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.export_btn.configure(state="normal" if self.link_rows else "disabled")

    def start(self):
        prepared = self._begin_task()
        if prepared is None:
            return
        urls, browser_path = prepared
        out_dir = self.out_var.get().strip()
        if not out_dir:
            self.running = False
            self._restore_buttons()
            self.log("请填写存储位置。")
            return
        core.save_output_dir(out_dir)
        worker = threading.Thread(
            target=self._worker,
            args=(urls, out_dir, self.quality.get(), self.conflict.get(), self._browser_kind(), browser_path),
            daemon=True,
        )
        worker.start()

    def fetch_links(self):
        prepared = self._begin_task()
        if prepared is None:
            return
        urls, browser_path = prepared
        worker = threading.Thread(
            target=self._fetch_worker,
            args=(urls, self.quality.get(), self._browser_kind(), browser_path),
            daemon=True,
        )
        worker.start()

    def export_links(self):
        if not self.link_rows:
            self.log("还没有可导出的地址。请先点「获取地址」。")
            return
        initial = self.out_var.get().strip() or core.DEFAULT_OUT
        if not os.path.isdir(initial):
            initial = core.DEFAULT_OUT
        path = filedialog.asksaveasfilename(
            title="导出下载地址",
            initialdir=initial,
            initialfile="视频下载链接.csv",
            defaultextension=".csv",
            filetypes=[("CSV 表格", "*.csv"), ("文本，每行一条地址", "*.txt")],
        )
        if not path:
            return
        try:
            core.export_video_links(self.link_rows, path)
        except OSError as exc:
            self.log(f"导出失败：{exc.strerror or exc.__class__.__name__}")
            return
        self.log(f"已导出 {len(self.link_rows)} 条地址：{path}")

    def _worker(self, urls, out_dir, quality, conflict, browser, browser_path):
        failed = None
        try:
            failed = core.download_urls(
                urls,
                out_dir,
                quality=quality,
                on_conflict=conflict,
                browser=browser,
                browser_path=browser_path,
                log=self.log,
                stop=self.stop_event.is_set,
            )
        except core.DownloadStopped:
            self.log("已停止下载。")
        except Exception:
            self.log("任务异常，已中止。")

        def finish():
            self._restore_buttons()
            if failed is None or self.stop_event.is_set():
                return
            if failed:
                self.log(f"任务结束，失败 {failed} 条。")
            else:
                self.log("任务结束，全部完成。")

        try:
            self.root.after(0, finish)
        except tk.TclError:
            pass

    def _fetch_worker(self, urls, quality, browser, browser_path):
        rows = []
        failed = None
        try:
            rows, failed = core.resolve_video_links(
                urls,
                quality=quality,
                browser=browser,
                browser_path=browser_path,
                log=self.log,
                stop=self.stop_event.is_set,
            )
        except core.DownloadStopped:
            self.log("已停止。")
        except Exception:
            self.log("任务异常，已中止。")

        def finish():
            self.link_rows = rows
            self._restore_buttons()
            if failed is None:
                return
            if self.stop_event.is_set():
                self.log(f"已停止。当前可导出 {len(rows)} 条地址。")
                return
            if not rows:
                self.log("没有获取到可导出的地址。")

        try:
            self.root.after(0, finish)
        except tk.TclError:
            pass

    def stop(self):
        if not self.running:
            return
        self.stop_event.set()
        self.log("正在停止，当前步骤会中断。")

    def _on_close(self):
        core.save_output_dir(self.out_var.get())
        self.stop_event.set()
        self.root.destroy()


def main():
    app = DownloaderApp()
    if os.environ.get("WX_SPH_GUI_EXIT") == "1":
        app.root.update_idletasks()
        app.root.geometry("1100x720")
        app.root.update()
        print(
            "GUI_OK {0}x{1} log={2}".format(
                app.root.winfo_width(),
                app.root.winfo_height(),
                app.log_text.winfo_height(),
            )
        )
        app.root.destroy()
        return 0
    app.root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
