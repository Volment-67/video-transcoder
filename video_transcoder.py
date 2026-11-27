# -*- coding: utf-8 -*-
"""
批量视频转码工具

把文件夹（含所有子文件夹）里的视频批量重编码成统一的分辨率 / 码率 / 帧率。
只依赖系统里的 ffmpeg，不需要装任何第三方 Python 包。

用法:
    python video_transcoder.py
"""

import locale
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import hashlib
import urllib.request
import zipfile

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

# ---------------------------------------------------------------- 常量

# 找不到 ffmpeg 时自动下载的版本。zeranoe 早关站了，官方也不再发 Windows 二进制，
# 所以这份包自己托管在仓库的 release 里，带哈希校验。
FFMPEG_VERSION = "3.4.2"
FFMPEG_ASSET = "ffmpeg-3.4.2-win64-static-min.zip"
FFMPEG_SHA256 = "845f1aab20c8283f8504a9d39a596b702e8b37b597b5e012a93b959d2c3bd86e"
# 下满这么多秒之后还慢于此速度，就换下一个源（直连 GitHub 在国内常常慢到不可用）
SLOW_AFTER_SECONDS = 20
SLOW_SPEED_BYTES = 60 * 1024
FFMPEG_SOURCES = [
    "https://github.com/Volment-67/video-transcoder/releases/download/"
    "ffmpeg-3.4.2/" + FFMPEG_ASSET,
    # 国内直连 GitHub 常常卡住，第二个走镜像
    "https://gh-proxy.com/https://github.com/Volment-67/video-transcoder/"
    "releases/download/ffmpeg-3.4.2/" + FFMPEG_ASSET,
]

VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".flv", ".m4v",
    ".webm", ".wmv", ".ts", ".mpg", ".mpeg", ".3gp",
}

OUT_DIR_NAME = "转码输出"
TMP_PREFIX = ".~tc_"

# 调 ffmpeg 时不弹出黑色控制台窗口
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

HEIGHT_CHOICES = ["原始（不缩放）", "480P", "720P", "1080P", "1440P", "2160P"]
BITRATE_CHOICES = ["自动（CRF 23）", "800k", "1500k", "2500k", "4000k", "6000k", "9000k"]
FPS_CHOICES = ["原始", "24", "30", "60"]
PRESET_CHOICES = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"]

ENC = locale.getpreferredencoding(False) or "utf-8"


# ---------------------------------------------------------------- 隐藏黑窗口

def _console_handle():
    if os.name != "nt":
        return None
    try:
        import ctypes
        return ctypes.windll.kernel32.GetConsoleWindow() or None
    except Exception:
        return None


def _console_process_count():
    """当前控制台里挂了多少个进程。0 表示这个系统调用不可用。"""
    return len(_console_pids())


# 控制台里出现这些进程，说明那是用户自己的终端窗口，不能碰
_SHELL_NAMES = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "zsh.exe",
    "wt.exe", "windowsterminal.exe", "mintty.exe", "conemu64.exe", "conhost.exe",
}

# 这些算"自己人"：py 启动器会先起自己再起 python，控制台里同时有两个
_PYTHON_NAMES = {"python.exe", "pythonw.exe", "py.exe"}


def _console_pids():
    if os.name != "nt":
        return []
    try:
        import ctypes
        buf = (ctypes.c_ulong * 64)()
        n = ctypes.windll.kernel32.GetConsoleProcessList(buf, 64)
        return [int(p) for p in buf[:n]]
    except Exception:
        return []


def _process_image_name(pid):
    if os.name != "nt" or not pid:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return ""


def _console_is_ours():
    """
    判断这个控制台是不是"为了启动我们才建的"。

    .py 双击时系统走 py.exe 启动器，控制台里有 py.exe 和 python.exe 两个进程，
    所以不能只数个数，得看进程名：出现 cmd/pwsh 这类终端就是用户自己的窗口，
    一律不动；全是 py/python 才说明是我们自己的。
    """
    if os.name != "nt":
        return False
    names = []
    for pid in _console_pids():
        name = _process_image_name(pid)
        if name:
            names.append(name.lower())
    if not names:
        return False                      # 认不出来就别乱动
    if any(n in _SHELL_NAMES for n in names):
        return False                      # 用户自己的终端
    return all(n in _PYTHON_NAMES for n in names)


def hide_own_console():
    """
    双击 .py 启动时，Windows 会给一个跟着我们一起起来的黑窗口，把它藏掉。

    只有确认这个控制台是为我们建的才动手，否则会把用户的命令行窗口弄没。
    """
    hwnd = _console_handle()
    if not hwnd:
        return False
    if not _console_is_ours():
        return False
    try:
        import ctypes
        ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- ffmpeg

def ffmpeg_home():
    """自动下载的 ffmpeg 放这里：%LOCALAPPDATA%\\video_transcoder\\bin\\ffmpeg.exe"""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "video_transcoder")


def ffmpeg_auto_path():
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    return os.path.join(ffmpeg_home(), "bin", exe_name)


def find_ffmpeg():
    """找一个能用的 ffmpeg，找不到返回 None。"""
    exe = shutil.which("ffmpeg")
    if exe and os.path.isfile(exe):
        return exe

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        ffmpeg_auto_path(),                              # 之前自动下载下来的
        os.path.join(here, exe_name),                    # 和脚本放一起（便携用法）
        os.path.join(here, "bin", exe_name),
        os.path.join(os.path.expanduser("~"), "ffmpeg", "bin", exe_name),
        os.path.join("C:\\", "ffmpeg", "bin", exe_name),
        os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"),
                     "ffmpeg", "bin", exe_name),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _sha256_of(path, blocksize=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(blocksize)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def ffmpeg_works(exe):
    """真的跑一下 -version，确认不是坏包。"""
    try:
        proc = subprocess.run([exe, "-version"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=20,
                              creationflags=CREATE_NO_WINDOW)
        return b"ffmpeg version" in (proc.stdout or b"")
    except Exception:
        return False


def download_ffmpeg(progress_cb=None, cancel_event=None):
    """
    下载 -> 校验 SHA256 -> 解压出 bin/ffmpeg.exe -> 试跑一次验证。

    progress_cb(bytes_done, total_bytes)，total_bytes 未知时传 0。
    成功返回 ffmpeg 路径，失败抛异常（异常信息是可以直接给用户看的）。

    策略：几个源挨个试，每个源先快速探一下速度，太慢就立刻换，
    不要在一个卡死的源上干等；如果全都太慢，最后再挑镜像死磕一次。
    """
    errors = []
    for url in FFMPEG_SOURCES:
        try:
            return _install_from_url(url, progress_cb, cancel_event, True)
        except _Cancelled:
            raise RuntimeError("已取消")
        except Exception as exc:
            errors.append(str(exc))
            continue

    if any("太慢" in e for e in errors):
        try:
            return _install_from_url(FFMPEG_SOURCES[-1], progress_cb, cancel_event, False)
        except _Cancelled:
            raise RuntimeError("已取消")
        except Exception as exc:
            errors.append("镜像重试也失败：%s" % exc)

    raise RuntimeError("自动下载失败：%s" % "；".join(errors[-2:]))


class _Cancelled(RuntimeError):
    pass


class _SlowSource(RuntimeError):
    def __init__(self, speed):
        super().__init__("这个源太慢（%.0f KB/s）" % (speed / 1024.0))


def _download_to(url, dest, progress_cb, cancel_event, allow_slow_abort):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        started = time.time()
        with open(dest, "wb") as f:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled("已取消")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress_cb is not None:
                    progress_cb(done, total)
                if allow_slow_abort:
                    elapsed = time.time() - started
                    if (elapsed >= SLOW_AFTER_SECONDS
                            and done / elapsed < SLOW_SPEED_BYTES):
                        raise _SlowSource(done / elapsed)


def _install_from_url(url, progress_cb, cancel_event, allow_slow_abort):
    tmp_zip = os.path.join(tempfile.gettempdir(), "vt_ffmpeg_download.zip")
    try:
        _download_to(url, tmp_zip, progress_cb, cancel_event, allow_slow_abort)

        actual = _sha256_of(tmp_zip)
        if actual.lower() != FFMPEG_SHA256.lower():
            raise RuntimeError("校验失败：下载到的文件 SHA256 不对（可能被中间人改过或没下完整）")

        target = ffmpeg_auto_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp_exe = target + ".part"
        with zipfile.ZipFile(tmp_zip) as zf:
            member = None
            for name in zf.namelist():
                if name.replace("\\", "/").lower().endswith("bin/ffmpeg.exe"):
                    member = name
                    break
            if member is None:
                raise RuntimeError("压缩包里没找到 bin/ffmpeg.exe")
            with zf.open(member) as src, open(tmp_exe, "wb") as dst:
                shutil.copyfileobj(src, dst)
        os.replace(tmp_exe, target)

        if not ffmpeg_works(target):
            raise RuntimeError("下载下来的 ffmpeg 跑不起来（系统不兼容或被拦截）")
        return target
    finally:
        if os.path.exists(tmp_zip):
            try:
                os.remove(tmp_zip)
            except Exception:
                pass



def _decode(raw):
    if not raw:
        return ""
    if isinstance(raw, bytes):
        return raw.decode(ENC, errors="replace")
    return raw


def probe_duration(ffmpeg, path):
    """用 ffmpeg -i 读时长（秒）。读不到返回 None。"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-i", path]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=30, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", _decode(proc.stderr))
    if not m:
        return None
    total = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return total if total > 0 else None


def build_scale_filter(height):
    """
    height 为 0 表示不缩放，但仍然把宽高纠正成偶数
    （libx264 要求偶数边长，否则直接报错退出）。
    """
    if height:
        return "scale=-2:%d" % height
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def _double_bitrate(bitrate):
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*$", str(bitrate))
    if not m:
        return bitrate
    return "%d%s" % (int(float(m.group(1)) * 2), m.group(2) or "")


def build_cmd(ffmpeg, src, dst, height=0, bitrate=None,
              fps=None, preset="medium", crf=23):
    """拼 ffmpeg 命令。bitrate 为 None 时走 CRF 恒定质量。"""
    cmd = [
        ffmpeg, "-hide_banner", "-nostdin",
        "-i", src,
        # 只要第一条视频流 + 音轨（如果有）；字幕和数据流丢掉，mp4 也装不下
        "-map", "0:v:0", "-map", "0:a?",
        "-sn", "-dn",
        "-vf", build_scale_filter(height),
        "-c:v", "libx264",
        "-preset", preset,
        # 不转成 yuv420p，10bit / 444 的源在手机和大部分播放器上会花屏或黑屏
        "-pix_fmt", "yuv420p",
    ]

    if bitrate:
        cmd += [
            "-b:v", bitrate,
            # bufsize 给 2 倍，码率曲线比 1:1 平滑，画质不会一阵好一阵坏
            "-maxrate", bitrate,
            "-bufsize", _double_bitrate(bitrate),
        ]
    else:
        cmd += ["-crf", str(crf)]

    if fps:
        cmd += ["-r", str(fps)]

    cmd += [
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        # 清掉显示旋转标签：像素已经转正了，再留标签播放器会转两次
        "-metadata:s:v:0", "rotate=0",
        # moov 挪到文件头，边下边播不卡
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        "-y", dst,
    ]
    return cmd


def _parse_hms(text):
    """'00:01:23.450000' -> 83.45；解析不了返回 None。"""
    m = re.match(r"^\s*(\d+):(\d+):(\d+(?:\.\d+)?)\s*$", text or "")
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _error_tail(err_text, lines=3):
    rows = [ln.strip() for ln in err_text.splitlines() if ln.strip()]
    if not rows:
        return ""
    return " | ".join(rows[-lines:])


def transcode_file(ffmpeg, src, dst, height=0, bitrate=None, fps=None,
                   preset="medium", progress_cb=None, cancel_event=None):
    """
    转一个文件。成功返回 (True, '')，失败返回 (False, 错误摘要)。

    先写同目录的临时文件，成功后再 os.replace 覆盖目标，
    中途失败或取消都不会把已有文件写坏。
    """
    tmp = os.path.join(os.path.dirname(dst), TMP_PREFIX + uuid.uuid4().hex + ".mp4")
    duration = probe_duration(ffmpeg, src)
    cmd = build_cmd(ffmpeg, src, tmp, height=height, bitrate=bitrate,
                    fps=fps, preset=preset)

    err_file = tempfile.TemporaryFile()
    proc = None
    ok = False
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err_file,
            creationflags=CREATE_NO_WINDOW,
        )
        last_frac = -1.0
        for raw in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                break
            line = _decode(raw).strip()
            if not line or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() != "out_time":
                continue
            cur = _parse_hms(val)
            if cur is None or not duration or progress_cb is None:
                continue
            frac = max(0.0, min(cur / duration, 1.0))
            if frac - last_frac >= 0.01 or frac >= 1.0:
                last_frac = frac
                progress_cb(frac)

        rc = proc.wait()

        err_file.seek(0)
        err_text = _decode(err_file.read()).strip()

        if cancel_event is not None and cancel_event.is_set():
            return False, "已取消"
        if rc != 0:
            return False, _error_tail(err_text) or ("ffmpeg 退出码 %d" % rc)
        if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            return False, "ffmpeg 没有产出有效文件"

        os.replace(tmp, dst)
        ok = True
        return True, ""
    except Exception as exc:
        return False, str(exc)
    finally:
        err_file.close()
        if not ok and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def scan_videos(folder):
    """递归扫视频文件，跳过输出目录和临时文件。"""
    found = []
    out_dir = os.path.normcase(os.path.join(folder, OUT_DIR_NAME))
    for dirpath, dirnames, filenames in os.walk(folder):
        # 不往输出目录里钻，否则第二次扫描会把自己转出来的东西再转一遍
        dirnames[:] = [
            d for d in dirnames
            if os.path.normcase(os.path.join(dirpath, d)) != out_dir
        ]
        for name in filenames:
            if name.startswith(TMP_PREFIX):
                continue
            if os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                found.append(os.path.join(dirpath, name))
    found.sort()
    return found


# ---------------------------------------------------------------- 界面

class App:
    def __init__(self, root):
        self.root = root
        self.root.title("批量视频转码工具")
        self._center(900, 340)

        self.ffmpeg = find_ffmpeg()
        self.files = []
        self.base_folder = ""
        self.running = False
        self.cancel_event = threading.Event()
        self.downloading = False
        self.dl_cancel = threading.Event()
        self.worker = None

        self._build_ui()
        self._refresh_ffmpeg_status()

        # 没有 ffmpeg 就自己去下，第一次启动不用用户操心
        if not self.ffmpeg:
            self.root.after(500, self.start_download)

    def _center(self, width, height):
        """按屏幕大小摆正窗口，别让它在小屏幕上压到任务栏。"""
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        width = min(width, sw - 40)
        height = min(height, sh - 120)
        x = max(0, (sw - width) // 2)
        y = max(0, (sh - height) // 2 - 20)
        self.root.geometry("%dx%d+%d+%d" % (width, height, x, y))
        self.root.minsize(760, 300)

    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        top = ttk.Frame(self.root)
        top.pack(side=tk.TOP, fill=tk.X, **pad)

        ttk.Button(top, text="选择文件夹...", command=self.choose_folder).pack(side=tk.LEFT)
        self.folder_label = ttk.Label(top, text="未选择文件夹", foreground="#666")
        self.folder_label.pack(side=tk.LEFT, padx=8)
        ttk.Button(top, text="打开输出目录",
                   command=self.open_output_dir).pack(side=tk.RIGHT)

        opts = ttk.LabelFrame(self.root, text="转码参数")
        opts.pack(side=tk.TOP, fill=tk.X, padx=6, pady=4)

        ttk.Label(opts, text="分辨率").grid(row=0, column=0, padx=(8, 2), pady=6, sticky="e")
        self.res_var = tk.StringVar(value=HEIGHT_CHOICES[0])
        ttk.Combobox(opts, textvariable=self.res_var, values=HEIGHT_CHOICES,
                     width=14, state="readonly").grid(row=0, column=1, pady=6)

        ttk.Label(opts, text="视频码率").grid(row=0, column=2, padx=(14, 2), sticky="e")
        self.bitrate_var = tk.StringVar(value=BITRATE_CHOICES[0])
        ttk.Combobox(opts, textvariable=self.bitrate_var, values=BITRATE_CHOICES,
                     width=14, state="readonly").grid(row=0, column=3, pady=6)

        ttk.Label(opts, text="帧率").grid(row=1, column=0, padx=(8, 2), pady=6, sticky="e")
        self.fps_var = tk.StringVar(value="原始")
        ttk.Combobox(opts, textvariable=self.fps_var, values=FPS_CHOICES,
                     width=14, state="readonly").grid(row=1, column=1, pady=6)

        ttk.Label(opts, text="编码预设").grid(row=1, column=2, padx=(14, 2), sticky="e")
        self.preset_var = tk.StringVar(value="veryfast")
        ttk.Combobox(opts, textvariable=self.preset_var, values=PRESET_CHOICES,
                     width=14, state="readonly").grid(row=1, column=3, pady=6)

        ttk.Label(opts, text="输出位置").grid(row=2, column=0, padx=(8, 2), pady=6, sticky="e")
        self.mode_var = tk.StringVar(value="subdir")
        mode = ttk.Frame(opts)
        mode.grid(row=2, column=1, columnspan=3, sticky="w")
        ttk.Radiobutton(mode, text="另存到「%s」文件夹（安全）" % OUT_DIR_NAME,
                        variable=self.mode_var, value="subdir").pack(side=tk.LEFT)
        ttk.Radiobutton(mode, text="原地覆盖原文件（不可恢复）",
                        variable=self.mode_var, value="inplace").pack(side=tk.LEFT, padx=12)

        self.ffmpeg_label = ttk.Label(opts, text="", foreground="#a00")
        self.ffmpeg_label.grid(row=3, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 6))

        btns = ttk.Frame(opts)
        btns.grid(row=3, column=3, sticky="e", padx=6, pady=(0, 6))
        self.dl_btn = ttk.Button(btns, text="自动下载 ffmpeg", command=self.start_download)
        self.dl_btn.pack(side=tk.LEFT)
        self.pick_btn = ttk.Button(btns, text="手动指定...", command=self.pick_ffmpeg)
        self.pick_btn.pack(side=tk.LEFT, padx=4)

        run = ttk.Frame(self.root)
        run.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(2, 4))

        self.start_btn = ttk.Button(run, text="开始转码", command=self.start)
        self.start_btn.pack(side=tk.LEFT)
        self.cancel_btn = ttk.Button(run, text="取消", command=self.cancel, state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.LEFT, padx=6)

        self.status_label = ttk.Label(run, text="等待选择文件夹")
        self.status_label.pack(side=tk.LEFT, padx=10)

        self.progress = ttk.Progressbar(self.root, orient="horizontal",
                                        mode="determinate", maximum=100, value=0)
        self.progress.pack(side=tk.TOP, fill=tk.X, padx=10, pady=(0, 6))

        # 日志只留两行，失败详情靠滚轮翻，别让它把窗口撑高
        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(0, 6))
        self.log = scrolledtext.ScrolledText(log_frame, height=2, state=tk.DISABLED)
        self.log.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4, pady=4)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _refresh_ffmpeg_status(self):
        if self.ffmpeg:
            self.ffmpeg_label.config(text="ffmpeg: %s" % self.ffmpeg,
                                     foreground="#2a7a2a")
            if hasattr(self, "dl_btn"):
                self.dl_btn.config(state=tk.DISABLED)
        else:
            self.ffmpeg_label.config(
                text="没找到 ffmpeg，会自动下载 %s（约 16MB）" % FFMPEG_VERSION,
                foreground="#a00")

    # ------------------------------------------------------------ 自动装 ffmpeg

    def start_download(self):
        if self.downloading or self.ffmpeg:
            return
        self.downloading = True
        self.dl_cancel.clear()
        self.dl_btn.config(state=tk.DISABLED)
        self.progress.config(value=0)
        self.status_label.config(text="正在下载 ffmpeg %s..." % FFMPEG_VERSION)
        self._say("没找到 ffmpeg，开始自动下载 %s（约 16MB，下完会校验 SHA256）"
                  % FFMPEG_VERSION)
        threading.Thread(target=self._download_worker, daemon=True).start()

    def _download_worker(self):
        try:
            exe = download_ffmpeg(progress_cb=self._on_dl_progress,
                                  cancel_event=self.dl_cancel)
            self._ui(self._on_dl_done, exe, "")
        except Exception as exc:
            self._ui(self._on_dl_done, "", str(exc))

    def _on_dl_progress(self, done, total):
        if total:
            pct = done * 100.0 / total
            text = ("下载 ffmpeg %s... %d%%（%.1f / %.1f MB）"
                    % (FFMPEG_VERSION, pct, done / 1048576.0, total / 1048576.0))
            self._ui(self._set_progress, pct)
        else:
            text = "下载 ffmpeg %s... %.1f MB" % (FFMPEG_VERSION, done / 1048576.0)
        self._ui(lambda: self.status_label.config(text=text))

    def _on_dl_done(self, exe, err):
        self.downloading = False
        self.progress.config(value=0)
        if exe:
            self.ffmpeg = exe
            self._refresh_ffmpeg_status()
            self.status_label.config(text="ffmpeg 已就绪")
            self._say("ffmpeg 装好了: %s" % exe)
        else:
            self.ffmpeg_label.config(text="ffmpeg 下载失败：" + err, foreground="#a00")
            self.status_label.config(text="ffmpeg 不可用，没法转码")
            self._say("自动下载失败: %s" % err)
            self._say("可以点「手动指定...」选一个已有的 ffmpeg.exe")
            self.dl_btn.config(state=tk.NORMAL)

    def choose_folder(self):
        if self.running:
            return
        folder = filedialog.askdirectory(title="选择包含视频的文件夹")
        if not folder:
            return
        self.base_folder = folder
        self.files = scan_videos(folder)
        self.folder_label.config(text=folder)

        if not self.files:
            self.status_label.config(text="这个文件夹里没找到可转的视频")
            self._say("扫描 %s：没有找到视频" % folder)
            return

        self.status_label.config(text="共 %d 个视频，可以开始" % len(self.files))
        self._say("找到 %d 个视频（含子文件夹）" % len(self.files))
        for f in self.files:
            self._say("  " + os.path.relpath(f, folder))

    def pick_ffmpeg(self):
        path = filedialog.askopenfilename(
            title="选择 ffmpeg 可执行文件",
            filetypes=[("ffmpeg", "*.exe" if os.name == "nt" else "*")])
        if path and os.path.isfile(path):
            self.ffmpeg = path
            self._refresh_ffmpeg_status()
            self._say("已指定 ffmpeg: %s" % path)

    def open_output_dir(self):
        if not self.base_folder:
            return
        target = os.path.join(self.base_folder, OUT_DIR_NAME)
        if not os.path.isdir(target):
            target = self.base_folder
        try:
            os.startfile(target)  # Windows 打开资源管理器
        except Exception:
            pass

    def _say(self, text):
        self.log.config(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.config(state=tk.DISABLED)

    def _ui(self, fn, *args):
        self.root.after(0, lambda: fn(*args))

    def start(self):
        if self.running:
            return
        if self.downloading:
            messagebox.showinfo("稍等", "ffmpeg 还在下载，装好会自动提示。")
            return
        if not self.files:
            messagebox.showwarning("提示", "先选一个包含视频的文件夹")
            return
        if not self.ffmpeg:
            messagebox.showerror("缺少 ffmpeg",
                                 "没找到 ffmpeg，还转不了。\n\n"
                                 "点「自动下载 ffmpeg」让它自己装，"
                                 "或者用「手动指定...」选一个已有的 ffmpeg.exe。")
            return

        height = self._read_height()
        bitrate = None if self.bitrate_var.get().startswith("自动") else self.bitrate_var.get()
        fps = None if self.fps_var.get() == "原始" else self.fps_var.get()
        preset = self.preset_var.get()
        mode = self.mode_var.get()

        if mode == "inplace":
            if not messagebox.askyesno(
                    "确认覆盖",
                    "原地覆盖会直接替换原文件，转坏了找不回来。\n\n"
                    "确定要这样干吗？（建议先用「另存」试一遍）"):
                return

        self.running = True
        self.cancel_event.clear()
        self.start_btn.config(state=tk.DISABLED)
        self.cancel_btn.config(state=tk.NORMAL)
        self.progress.config(value=0)
        self._say("-" * 40)
        self._say("开始转码：%d 个文件" % len(self.files))

        self.worker = threading.Thread(
            target=self._run_batch,
            args=(height, bitrate, fps, preset, mode),
            daemon=True)
        self.worker.start()

    def _read_height(self):
        text = self.res_var.get()
        if "原始" in text:
            return 0
        m = re.search(r"(\d+)P", text)
        return int(m.group(1)) if m else 0

    def _dest_for(self, src, mode):
        stem = os.path.splitext(os.path.basename(src))[0]
        if mode == "inplace":
            return os.path.join(os.path.dirname(src), stem + ".mp4")
        rel_dir = os.path.relpath(os.path.dirname(src), self.base_folder)
        if rel_dir == ".":
            rel_dir = ""
        return os.path.join(self.base_folder, OUT_DIR_NAME, rel_dir, stem + ".mp4")

    def _run_batch(self, height, bitrate, fps, preset, mode):
        total = len(self.files)
        done = 0
        failed = []
        started = time.time()

        for idx, src in enumerate(self.files):
            if self.cancel_event.is_set():
                break

            name = os.path.relpath(src, self.base_folder)
            dst = self._dest_for(src, mode)

            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
            except Exception as exc:
                failed.append((src, "建输出目录失败: %s" % exc))
                self._ui(self._say, "[失败] %s :: 建输出目录失败" % name)
                continue

            self._ui(self._set_status, "正在转码 %d/%d · %s" % (idx + 1, total, name))

            def on_progress(frac, i=idx):
                self._ui(self._set_progress, (i + frac) / total * 100.0)

            ok, msg = transcode_file(
                self.ffmpeg, src, dst,
                height=height, bitrate=bitrate, fps=fps, preset=preset,
                progress_cb=on_progress, cancel_event=self.cancel_event)

            if ok:
                done += 1
                self._ui(self._say, "[完成] %s" % name)
            else:
                failed.append((src, msg))
                self._ui(self._say, "[失败] %s :: %s" % (name, msg))
                if msg == "已取消":
                    break

            self._ui(self._set_progress, (idx + 1) / total * 100.0)

        self._ui(self._finish, done, failed, time.time() - started)

    def _set_status(self, text):
        self.status_label.config(text=text)

    def _set_progress(self, value):
        self.progress.config(value=value)

    def _finish(self, done, failed, elapsed):
        self.running = False
        self.start_btn.config(state=tk.NORMAL)
        self.cancel_btn.config(state=tk.DISABLED)

        mins, secs = divmod(int(elapsed), 60)
        head = "全部完成：成功 %d 个" % done
        if failed:
            head += "，失败 %d 个" % len(failed)
        head += "，用时 %d 分 %d 秒" % (mins, secs)

        self.status_label.config(text=head)
        self._say(head)
        if failed:
            self._say("失败清单：")
            for src, msg in failed:
                self._say("  %s :: %s" % (os.path.basename(src), msg))

    def cancel(self):
        if not self.running:
            return
        self.cancel_event.set()
        self.status_label.config(text="正在取消...")
        self._say("已请求取消，等当前文件停下")

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("还在转码",
                                       "现在退出会中断当前文件（原文件不会被写坏）。确定退出？"):
                return
            self.cancel_event.set()
        if self.downloading:
            self.dl_cancel.set()
        self.root.destroy()


def relaunch_without_console():
    """
    双击 .py 时，Windows 会先用 python.exe 起一个黑窗口。

    光 ShowWindow 隐藏有时会晚半拍（还是闪一下），更彻底的办法是拿 pythonw.exe
    把自己重新拉起来再退出：pythonw 压根不建控制台，黑窗口连出现都不会出现。

    只在"这个控制台是为我们建的"时才这么做——从命令行启动的话里面有 shell，
    那是用户自己的终端，我们直接退出会把他的命令窗口弄没。
    """
    if os.name != "nt" or getattr(sys, "frozen", False):
        return False
    if os.environ.get("VT_NO_RELAUNCH"):
        return False
    if not _console_handle() or not _console_is_ours():
        return False
    if not sys.argv or not sys.argv[0]:
        return False

    exe = sys.executable or ""
    if exe.lower().endswith("pythonw.exe"):
        return False
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if not os.path.isfile(pythonw):
        return False

    env = dict(os.environ)
    env["VT_NO_RELAUNCH"] = "1"
    try:
        subprocess.Popen([pythonw, os.path.abspath(sys.argv[0])] + sys.argv[1:],
                         env=env, close_fds=True)
        return True
    except Exception:
        return False


def main():
    # 先试"换 pythonw 重启"，不行再退回到直接隐藏窗口
    if relaunch_without_console():
        return
    hide_own_console()

    root = tk.Tk()
    App(root)
    # 保险：个别系统上控制台窗口比进程晚一点才建出来，再补一次
    root.after(300, hide_own_console)
    root.mainloop()


if __name__ == "__main__":
    main()
