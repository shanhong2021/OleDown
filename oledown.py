# -*- coding: utf-8 -*-
"""剧集批量下载器（欧乐影院 olevod.com）

用法：
1. 打开欧乐影院任意剧集播放页，复制浏览器地址栏网址；
2. 粘贴到软件里点「解析」，列出全部集数；
3. 点「下载全部」，自动用 ffmpeg 直接保存每集到所选文件夹（不重新编码，速度快、画质无损）。

也可直接粘贴其他网站的单条 m3u8 链接下载单个视频。
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "剧集批量下载器 · 欧乐影院"
API_HOST = "https://api.olelive.com"
PAGE_REFERER = "https://www.olevod.com/"
UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
FF_HEADERS = ("User-Agent: " + UA_BROWSER + "\r\n"
              "Referer: " + PAGE_REFERER + "\r\n")
WORKERS = 3
CFG_PATH = Path.home() / ".oledown.json"


# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------
def get_ffmpeg() -> str:
    """获取可用的 ffmpeg 路径（优先用内置的 imageio-ffmpeg）。"""
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    for cand in ("ffmpeg", r"D:\ffmpeg\bin\ffmpeg.exe"):
        try:
            subprocess.run([cand, "-version"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True)
            return cand
        except Exception:
            continue
    raise RuntimeError("找不到 ffmpeg，请安装 ffmpeg 或 imageio-ffmpeg")


def _vv(e: int | str) -> str:
    """欧乐接口的 _vv 签名（由网页 JS 的 fe() 函数移植到 Python）。"""
    t = str(e)
    cols: list[list[str]] = [[], [], [], []]
    for ch in t:
        s = format(ord(ch), "b")
        cols[0].append(s[2:3])
        cols[1].append(s[3:4])
        cols[2].append(s[4:5])
        cols[3].append(s[5:])
    parts = [format(int("".join(c), 2), "x").zfill(3) for c in cols]
    n = hashlib.md5(t.encode()).hexdigest()
    return n[0:3] + parts[0] + n[6:11] + parts[1] + n[14:19] + parts[2] + n[22:27] + parts[3] + n[30:]


def api_get(path: str) -> dict:
    """请求欧乐接口，返回 JSON。"""
    last_err: Exception | None = None
    for attempt in range(3):
        params = {"_vv": _vv(int(time.time()) + attempt)}
        url = API_HOST + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "User-Agent": UA_BROWSER, "Referer": PAGE_REFERER,
            "Accept": "application/json, text/plain, */*"})
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.2)
    raise RuntimeError(f"接口请求失败：{last_err}")


def sanitize_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "", name).strip().strip(".")
    return name or "未命名视频"


def fmt_time(sec: float) -> str:
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def probe_duration(path: str) -> float:
    """用 ffmpeg -i 读时长（秒），失败返回 0。"""
    try:
        r = subprocess.run([get_ffmpeg(), "-hide_banner", "-i", path],
                           capture_output=True, text=True, errors="ignore")
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def parse_ep_spec(text: str) -> set[int]:
    """解析集数范围，例如 "3-5,8,12" / "5-10" / "01，03". 返回集数集合。"""
    out: set[int] = set()
    for part in re.split(r"[,，、;；\s]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~～—到至]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            if a < 1:
                raise ValueError("集数必须从 1 开始")
            out.update(range(a, b + 1))
        elif part.isdigit():
            n = int(part)
            if n < 1:
                raise ValueError("集数必须从 1 开始")
            out.add(n)
        else:
            raise ValueError(f"看不懂「{part}」，请写成 3-5,8,12 这样")
    if not out:
        raise ValueError("没有有效的集数")
    return out


# ----------------------------------------------------------------------------
# 解析剧集
# ----------------------------------------------------------------------------
def parse_target(text: str) -> dict:
    """把用户输入（网址/数字/m3u8 直链）解析成 {kind, id, title, eps}。"""
    text = text.strip().strip("'\"")
    if not text:
        raise ValueError("请先粘贴剧集网址")

    # 1) 直接是 m3u8 视频流
    if re.search(r"\.m3u8(\?|$)", text, re.I):
        name = sanitize_name(Path(urllib.parse.urlparse(text).path).stem or "视频")
        return {"kind": "single", "title": name,
                "eps": [{"index": 1, "title": name, "url": text}]}

    # 2) 从网址里提取剧集 id（如 https://www.olevod.com/details-1-84001.html）
    vid = None
    m = re.search(r"details-\d+-(\d+)", text)
    if m:
        vid = m.group(1)
    if vid is None and re.fullmatch(r"\d{2,9}", text):
        vid = text
    if vid is None:
        # 页面里再找一次
        try:
            req = urllib.request.Request(text, headers={"User-Agent": UA_BROWSER})
            with urllib.request.urlopen(req, timeout=20) as resp:
                html = resp.read().decode("utf-8", "ignore")
            m = (re.search(r"details-\d+-(\d+)", html)
                 or re.search(r"vod/detail/(\d+)", html))
            if m:
                vid = m.group(1)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"无法识别这个网址：{exc}") from exc
    if not vid:
        raise ValueError("网址里没找到剧集编号，请粘贴欧乐影院「详情/播放页」的网址，"
                         "例如 https://www.olevod.com/details-1-84001.html")

    # 3) 调详情接口拿剧名和每集地址
    j = api_get(f"/v1/pub/vod/detail/{vid}/true")
    if j.get("code") != 0 or not isinstance(j.get("data"), dict):
        j = api_get(f"/v1/pub/vod/detail/{vid}/false")
    if j.get("code") != 0 or not isinstance(j.get("data"), dict):
        raise ValueError(f"接口没返回这部剧的信息：{str(j)[:120]}")
    d = j["data"]
    name = sanitize_name(d.get("name") or f"剧集{vid}")
    raw = d.get("urls") or []
    eps = []
    for i, x in enumerate(raw):
        if not isinstance(x, dict) or not x.get("url"):
            continue
        idx = int(x.get("index") or (i + 1))
        title = (x.get("title") or f"第{idx:02d}集").strip()
        eps.append({"index": idx, "title": title, "url": x["url"]})
    eps.sort(key=lambda e: e["index"])
    if not eps:
        raise ValueError("接口返回了这部剧，但没有可用的播放地址")
    return {"kind": "list", "title": name, "eps": eps}


# ----------------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------------
class Downloader:
    def __init__(self, log_q: queue.Queue, stop_event: threading.Event):
        self.q = log_q
        self.stop = stop_event
        self.procs: dict[int, subprocess.Popen] = {}
        self.lock = threading.Lock()

    def cancel(self) -> None:
        self.stop.set()
        with self.lock:
            for p in list(self.procs.values()):
                try:
                    p.terminate()
                except Exception:
                    pass

    def run_pool(self, tasks: list[dict], out_dir: Path, drama: str, multi: bool) -> None:
        pending = list(tasks)
        threads = []
        for _ in range(min(WORKERS, max(1, len(pending)))):
            t = threading.Thread(target=self._worker, args=(pending, out_dir, drama, multi), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
        self.q.put(("done", None))

    def _worker(self, pending: list[dict], out_dir: Path, drama: str, multi: bool) -> None:
        while not self.stop.is_set():
            try:
                item = pending.pop(0)
            except IndexError:
                return
            self._download(item, out_dir, drama, multi)

    def _download(self, item: dict, out_dir: Path, drama: str, multi: bool) -> None:
        ep = item["index"]
        fname = f"{drama}{ep:02d}.mp4" if multi else f"{drama}.mp4"
        dst = out_dir / fname
        tmp = out_dir / (fname[:-4] + ".part.mp4")
        if dst.exists() and dst.stat().st_size > 20 * 1024 * 1024:
            dur = probe_duration(str(dst))
            self.q.put(("ep", (ep, "已存在", f"{dst.stat().st_size / 1048576:.0f}MB {fmt_time(dur)}")))
            return
        exe = get_ffmpeg()
        err_tail = ""
        for attempt in range(1, 4):
            if self.stop.is_set():
                self.q.put(("ep", (ep, "已停止", "")))
                return
            self.q.put(("ep", (ep, "下载中", f"第{attempt}次")))
            cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
                   "-headers", FF_HEADERS, "-i", item["url"],
                   "-c", "copy", "-movflags", "+faststart",
                   "-progress", "pipe:1", "-nostats", str(tmp)]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, errors="ignore", bufsize=1)
            except Exception as exc:  # noqa: BLE001
                self.q.put(("ep", (ep, "失败", str(exc)[:80])))
                return
            with self.lock:
                self.procs[ep] = proc
            err_lines: list[str] = []

            def drain_err() -> None:
                try:
                    for line in proc.stderr:  # type: ignore[union-attr]
                        err_lines.append(line.strip())
                        if len(err_lines) > 40:
                            del err_lines[:-30]
                except Exception:
                    pass

            te = threading.Thread(target=drain_err, daemon=True)
            te.start()
            last_upd = 0.0
            try:
                for line in proc.stdout:  # type: ignore[union-attr]
                    if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                        try:
                            us = int(line.split("=", 1)[1].strip())
                        except ValueError:
                            continue
                        now = time.time()
                        if now - last_upd > 1.0:
                            last_upd = now
                            self.q.put(("prog", (ep, us / 1e6)))
                    elif line.startswith("progress=end"):
                        pass
            except Exception:
                pass
            proc.wait()
            te.join(timeout=2)
            with self.lock:
                self.procs.pop(ep, None)
            if self.stop.is_set():
                tmp.unlink(missing_ok=True)
                self.q.put(("ep", (ep, "已停止", "")))
                return
            size = tmp.stat().st_size if tmp.exists() else 0
            if proc.returncode == 0 and size > 10 * 1024 * 1024:
                dur = probe_duration(str(tmp))
                os.replace(tmp, dst)
                self.q.put(("ep", (ep, "完成", f"{size / 1048576:.0f}MB {fmt_time(dur)}")))
                return
            err_tail = " / ".join([x for x in err_lines if x][-2:]) or f"退出码{proc.returncode} 大小{size}"
            tmp.unlink(missing_ok=True)
            time.sleep(1.5)
        self.q.put(("ep", (ep, "失败", err_tail[:120])))


# ----------------------------------------------------------------------------
# 界面
# ----------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("860x640")
        self.minsize(760, 560)
        self.configure(bg="#f5f7fb")
        try:
            ico = Path(__file__).with_name("OleDown.ico")
            if ico.exists():
                self.iconbitmap(str(ico))
        except Exception:
            pass

        self.q: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.dl = Downloader(self.q, self.stop_event)
        self.info: dict | None = None
        self.rows: dict[int, str] = {}
        self.ep_state: dict[int, str] = {}
        self.total = 0
        self.finished = 0
        self.running = False

        self._build_ui()
        self._load_cfg()
        self.after(100, self._poll)

    # ---------------- UI 布局 ----------------
    def _build_ui(self) -> None:
        pad = {"padx": 12, "pady": 6}
        top = tk.Frame(self, bg="#f5f7fb")
        top.pack(fill="x", **pad)
        tk.Label(top, text="剧集网址", bg="#f5f7fb", font=("Microsoft YaHei UI", 10)).grid(row=0, column=0, sticky="w")
        self.var_url = tk.StringVar()
        self.ent_url = ttk.Entry(top, textvariable=self.var_url, font=("Microsoft YaHei UI", 10))
        self.ent_url.grid(row=0, column=1, sticky="ew", padx=(8, 8), ipady=3)
        self.btn_parse = ttk.Button(top, text="解析剧集", command=self.on_parse)
        self.btn_parse.grid(row=0, column=2, ipadx=6)

        tk.Label(top, text="保存到", bg="#f5f7fb", font=("Microsoft YaHei UI", 10)).grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_dir = tk.StringVar(value=r"F:\视频照片")
        self.ent_dir = ttk.Entry(top, textvariable=self.var_dir, font=("Microsoft YaHei UI", 10))
        self.ent_dir.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(8, 0), ipady=3)
        self.btn_dir = ttk.Button(top, text="选择文件夹…", command=self.on_pick_dir)
        self.btn_dir.grid(row=1, column=2, rowspan=1, pady=(8, 0))

        tk.Label(top, text="集数", bg="#f5f7fb", font=("Microsoft YaHei UI", 10)).grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.var_eps = tk.StringVar()
        epsf = tk.Frame(top, bg="#f5f7fb")
        epsf.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        self.ent_eps = ttk.Entry(epsf, textvariable=self.var_eps, font=("Microsoft YaHei UI", 10), width=18)
        self.ent_eps.pack(side="left", ipady=3)
        tk.Label(epsf, text="留空 = 全部集数；只下部分就填范围，例如 3-5,8,12", bg="#f5f7fb",
                 fg="#6b7280", font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 0))
        top.columnconfigure(1, weight=1)

        self.lbl_info = tk.Label(self, text="提示：把欧乐影院播放页网址粘贴进来，例如 https://www.olevod.com/details-1-84001.html",
                                 bg="#f5f7fb", fg="#5b6577", anchor="w", font=("Microsoft YaHei UI", 9))
        self.lbl_info.pack(fill="x", padx=14)

        bar = tk.Frame(self, bg="#f5f7fb")
        bar.pack(fill="x", padx=12, pady=(8, 4))
        self.btn_all = ttk.Button(bar, text="开始下载", command=self.on_download_range, state="disabled")
        self.btn_all.pack(side="left")
        self.btn_sel = ttk.Button(bar, text="下载选中", command=self.on_download_selected, state="disabled")
        self.btn_sel.pack(side="left", padx=(8, 0))
        self.btn_stop = ttk.Button(bar, text="停止", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=(8, 0))
        self.btn_open = ttk.Button(bar, text="打开保存文件夹", command=self.on_open_dir)
        self.btn_open.pack(side="left", padx=(8, 0))
        self.lbl_prog = tk.Label(bar, text="", bg="#f5f7fb", fg="#2563eb", font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_prog.pack(side="right")

        # 列表
        wrap = tk.Frame(self, bg="#ffffff", highlightbackground="#dfe5ef", highlightthickness=1)
        wrap.pack(fill="both", expand=True, padx=12, pady=(2, 6))
        cols = ("ep", "name", "status", "detail")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="extended")
        self.tree.heading("ep", text="集")
        self.tree.heading("name", text="标题")
        self.tree.heading("status", text="状态")
        self.tree.heading("detail", text="大小 / 时长")
        self.tree.column("ep", width=54, anchor="center", stretch=False)
        self.tree.column("name", width=380, anchor="w")
        self.tree.column("status", width=90, anchor="center", stretch=False)
        self.tree.column("detail", width=160, anchor="w", stretch=False)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("ok", foreground="#15803d")
        self.tree.tag_configure("fail", foreground="#b91c1c")
        self.tree.tag_configure("run", foreground="#1d4ed8")

        # 日志
        logf = tk.Frame(self, bg="#f5f7fb")
        logf.pack(fill="x", padx=12, pady=(0, 10))
        self.txt = tk.Text(logf, height=7, state="disabled", bg="#0f172a", fg="#e2e8f0",
                           font=("Consolas", 9), relief="flat", wrap="word")
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=lsb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        self.ent_url.bind("<Return>", lambda _e: self.on_parse())

    # ---------------- 配置 ----------------
    def _load_cfg(self) -> None:
        try:
            cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            if cfg.get("dir") and Path(cfg["dir"]).exists():
                self.var_dir.set(cfg["dir"])
            if cfg.get("url"):
                self.var_url.set(cfg["url"])
            if cfg.get("eps"):
                self.var_eps.set(cfg["eps"])
        except Exception:
            pass

    def _save_cfg(self) -> None:
        try:
            CFG_PATH.write_text(json.dumps({"dir": self.var_dir.get(), "url": self.var_url.get(),
                                            "eps": self.var_eps.get()},
                                           ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ---------------- 日志 ----------------
    def log(self, msg: str) -> None:
        self.txt.configure(state="normal")
        self.txt.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    # ---------------- 交互 ----------------
    def on_pick_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.var_dir.get() or str(Path.home()))
        if d:
            self.var_dir.set(str(Path(d)))

    def on_open_dir(self) -> None:
        d = Path(self.var_dir.get())
        if not d.exists():
            messagebox.showinfo("提示", f"文件夹还不存在：{d}")
            return
        try:
            os.startfile(str(d))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打不开", str(exc))

    def on_parse(self) -> None:
        text = self.var_url.get().strip()
        if not text:
            messagebox.showinfo("提示", "请先粘贴剧集网址")
            return
        self.btn_parse.configure(state="disabled")
        self.lbl_info.configure(text="正在解析…", fg="#2563eb")
        self.log(f"解析：{text}")

        def work() -> None:
            try:
                info = parse_target(text)
                self.q.put(("parsed", info))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("parse_err", str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def on_download_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表里选中要下载的集数（可按住 Ctrl/Shift 多选）")
            return
        eps = {int(self.tree.item(i, "values")[0]) for i in sel}
        self.start_download(eps)

    def on_download_range(self) -> None:
        """按「集数」框下载：留空=全部，填写如 3-5,8,12 只下这些集。"""
        if not self.info or self.running:
            return
        text = self.var_eps.get().strip()
        if not text:
            self.start_download(None)
            return
        try:
            wanted = parse_ep_spec(text)
        except ValueError as exc:
            messagebox.showwarning("集数格式不对", f"{exc}\n\n正确写法例如：3-5,8,12（也支持 5-10、01、03）")
            return
        have = {e["index"] for e in self.info["eps"]}
        missing = sorted(wanted - have)
        if missing:
            messagebox.showwarning("集数超出范围",
                                   f"这部剧只有 {min(have)}–{max(have)} 集，没有：{missing}")
            return
        self.start_download(wanted)

    def on_stop(self) -> None:
        if not self.running:
            return
        self.stop_event.set()
        self.dl.cancel()
        self.log("已请求停止，等当前片段结束…")
        self.btn_stop.configure(state="disabled")

    def start_download(self, only_eps: set[int] | None) -> None:
        if not self.info or self.running:
            return
        out_dir = Path(self.var_dir.get().strip() or r"F:\视频照片")
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("保存路径不可用", str(exc))
            return
        self._save_cfg()
        multi = len(self.info["eps"]) > 1
        tasks = [e for e in self.info["eps"] if only_eps is None or e["index"] in only_eps]
        if not tasks:
            return
        self.running = True
        self.stop_event.clear()
        self.finished = 0
        self.total = len(tasks)
        self.btn_all.configure(state="disabled")
        self.btn_sel.configure(state="disabled")
        self.btn_parse.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.lbl_prog.configure(text=f"已完成 0/{self.total}")
        self.log(f"开始下载《{self.info['title']}》共 {self.total} 集 → {out_dir}")
        threading.Thread(target=self.dl.run_pool,
                         args=(tasks, out_dir, self.info["title"], multi), daemon=True).start()

    # ---------------- 事件轮询 ----------------
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "parsed":
                    self._on_parsed(payload)
                elif kind == "parse_err":
                    self.btn_parse.configure(state="normal")
                    self.lbl_info.configure(text="解析失败", fg="#b91c1c")
                    self.log("解析失败：" + payload)
                    messagebox.showerror("解析失败", payload)
                elif kind == "ep":
                    self._on_ep(payload)
                elif kind == "prog":
                    self._on_prog(payload)
                elif kind == "done":
                    self._on_done()
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _on_parsed(self, info: dict) -> None:
        self.info = info
        self.btn_parse.configure(state="normal")
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.ep_state.clear()
        for e in info["eps"]:
            iid = self.tree.insert("", "end", values=(e["index"], e["title"], "等待", ""))
            self.rows[e["index"]] = iid
        self.lbl_info.configure(
            text=f"《{info['title']}》共 {len(info['eps'])} 集 —— 集数留空=全下，或填 3-5,8,12 只下这些，再点「开始下载」",
            fg="#15803d")
        self.btn_all.configure(state="normal")
        self.btn_sel.configure(state="normal")
        self.log(f"解析成功：《{info['title']}》 {len(info['eps'])} 集")

    def _on_ep(self, payload: tuple) -> None:
        ep, status, detail = payload
        iid = self.rows.get(ep)
        if not iid:
            return
        vals = list(self.tree.item(iid, "values"))
        vals[2] = status
        vals[3] = detail
        tag = "ok" if status in ("完成", "已存在") else ("fail" if status in ("失败", "已停止") else "run")
        self.tree.item(iid, values=vals, tags=(tag,))
        if status in ("完成", "已存在"):
            if self.ep_state.get(ep) not in ("完成", "已存在"):
                self.finished += 1
                self.lbl_prog.configure(text=f"已完成 {self.finished}/{self.total}")
                self.log(f"第{ep:02d}集 {status} {detail}")
            self.ep_state[ep] = status
        elif status in ("失败", "已停止"):
            self.ep_state[ep] = status
            self.log(f"第{ep:02d}集 {status} {detail}")
        else:
            self.ep_state[ep] = status

    def _on_prog(self, payload: tuple) -> None:
        ep, sec = payload
        iid = self.rows.get(ep)
        if iid and self.ep_state.get(ep) == "下载中":
            vals = list(self.tree.item(iid, "values"))
            vals[2] = "下载中"
            vals[3] = f"已下载 {fmt_time(sec)}"
            self.tree.item(iid, values=vals)

    def _on_done(self) -> None:
        self.running = False
        self.btn_all.configure(state="normal")
        self.btn_sel.configure(state="normal")
        self.btn_parse.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        ok = sum(1 for v in self.ep_state.values() if v in ("完成", "已存在"))
        bad = [ep for ep, v in self.ep_state.items() if v in ("失败", "已停止")]
        msg = f"下载结束：成功 {ok} 集" + (f"，失败/未完成 {sorted(bad)}" if bad else "")
        self.log(msg)
        self.lbl_prog.configure(text=msg if not bad else f"成功 {ok}，失败 {len(bad)}")


def main() -> None:
    try:
        app = App()
        app.mainloop()
    except Exception as exc:  # noqa: BLE001
        try:
            Path(__file__).with_name("oledown_error.log").write_text(
                repr(exc) + "\n" + __import__("traceback").format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
