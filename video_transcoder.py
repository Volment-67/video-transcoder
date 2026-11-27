import tkinter as tk
from tkinter import filedialog, ttk, StringVar, Menu
import threading
import subprocess
import os
import uuid
import shutil

# ---------- 固定配置 ----------
FIXED_FPS = 30
CACHE_DIR = "video_cache"   # 仅用作临时文件目录
# ---------------------------------

class BatchConverter:
    def __init__(self, root):
        self.root = root
        self.root.title("批量视频转码工具 (原地覆盖版)")

        # 状态
        self.video_files = []
        self.base_folder = ""
        self.is_converting = False
        self.target_height = 1080
        self.video_bitrate = "1200k"
        self.encoding_preset = "fast"

        os.makedirs(CACHE_DIR, exist_ok=True)

        # ---- 标准顶层菜单栏 ----
        menubar = Menu(root)

        file_menu = Menu(menubar, tearoff=0)
        file_menu.add_command(label="打开文件夹...", command=self.open_folder)
        file_menu.add_separator()
        file_menu.add_command(label="退出", command=self.on_closing)
        menubar.add_cascade(label="文件", menu=file_menu)

        options_menu = Menu(menubar, tearoff=0)
        options_menu.add_command(label="清理临时文件", command=self.clear_cache)
        menubar.add_cascade(label="选项", menu=options_menu)

        self.root.config(menu=menubar)

        # ---- 控制参数区 ----
        param_frame = tk.Frame(root)
        param_frame.pack(side=tk.TOP, fill=tk.X, pady=5)

        tk.Label(param_frame, text="文件列表:").pack(side=tk.LEFT, padx=2)
        self.list_var = StringVar(value="暂无文件")
        self.list_menu = ttk.Combobox(param_frame, textvariable=self.list_var, width=35, state="readonly")
        self.list_menu.pack(side=tk.LEFT, padx=2)

        # 打开文件夹按钮
        tk.Button(param_frame, text="📂 选择文件夹", command=self.open_folder).pack(side=tk.LEFT, padx=5)

        # 转码参数
        tk.Label(param_frame, text="高度:").pack(side=tk.LEFT, padx=2)
        self.res_var = StringVar(value="1080P")
        res_menu = ttk.Combobox(param_frame, textvariable=self.res_var,
                                values=["自适应", "480P", "720P", "1080P", "1920P"],
                                width=6, state="readonly")
        res_menu.pack(side=tk.LEFT, padx=2)

        tk.Label(param_frame, text="码率:").pack(side=tk.LEFT, padx=2)
        self.bitrate_var = StringVar(value="1200k")
        bitrate_menu = ttk.Combobox(param_frame, textvariable=self.bitrate_var,
                                    values=["200k", "500k", "800k", "1200k", "2000k", "4800k"],
                                    width=7, state="readonly")
        bitrate_menu.pack(side=tk.LEFT, padx=2)

        tk.Label(param_frame, text="预设:").pack(side=tk.LEFT, padx=2)
        self.preset_var = StringVar(value="fast")
        preset_menu = ttk.Combobox(param_frame, textvariable=self.preset_var,
                                   values=["ultrafast", "superfast", "fast", "medium", "slow"],
                                   width=7, state="readonly")
        preset_menu.pack(side=tk.LEFT, padx=2)

        # 批量转码按钮
        self.convert_btn = tk.Button(param_frame, text="⚡ 开始批量转码", command=self.start_batch_transcode, bg="#e1f5fe")
        self.convert_btn.pack(side=tk.LEFT, padx=10)

        # 底部进度条和状态
        self.progress_bar = ttk.Progressbar(root, orient="horizontal", length=400, mode="determinate")
        self.progress_bar.pack(side=tk.BOTTOM, pady=5, fill=tk.X, padx=10)

        self.info_label = tk.Label(root, text="请选择包含 .mp4 文件的文件夹（含子文件夹）", font=("Arial", 9))
        self.info_label.pack(side=tk.BOTTOM, pady=5)

    # ---------------- 选择文件夹（递归扫描） ----------------
    def open_folder(self):
        folder_path = filedialog.askdirectory(title="选择包含视频的文件夹")
        if not folder_path:
            return

        self.base_folder = folder_path

        # 递归抓取所有子文件夹里的 .mp4（不区分大小写）
        found = []
        for dirpath, dirnames, filenames in os.walk(folder_path):
            for fn in filenames:
                if fn.lower().endswith(".mp4"):
                    found.append(os.path.join(dirpath, fn))
        found.sort()

        self.video_files = found

        if not found:
            self.list_menu['values'] = []
            self.list_var.set("")
            self.info_label.config(text="❌ 该文件夹及其子文件夹中没有找到 .mp4 文件")
            return

        # 下拉框里显示相对路径，方便看清是哪个子文件夹的文件
        display = [os.path.relpath(p, folder_path) for p in found]
        self.list_var.set("")
        self.list_menu['values'] = display
        self.list_menu.current(0)

        self.info_label.config(
            text=f"已找到 {len(found)} 个视频（含所有子文件夹）。"
                 f"⚠️ 转码完成后将【直接覆盖原文件】，请点击「开始批量转码」"
        )

    # ---------------- 清理临时文件 ----------------
    def clear_cache(self):
        count = 0
        if os.path.exists(CACHE_DIR):
            for f in os.listdir(CACHE_DIR):
                if f.lower().endswith(".mp4"):
                    try:
                        os.remove(os.path.join(CACHE_DIR, f))
                        count += 1
                    except Exception:
                        pass
        self.info_label.config(text=f"已清理 {count} 个临时文件")

    # ---------------- 开始批量转码 ----------------
    def start_batch_transcode(self):
        if not self.video_files:
            self.info_label.config(text="⚠️ 请先选择文件夹")
            return

        if self.is_converting:
            self.info_label.config(text="⏳ 已有转码任务正在进行...")
            return

        # 读取参数
        res_str = self.res_var.get()
        if res_str == "自适应":
            self.target_height = 0
        else:
            self.target_height = int(res_str.replace("P", ""))

        self.video_bitrate = self.bitrate_var.get()
        self.encoding_preset = self.preset_var.get()

        self.is_converting = True
        self.convert_btn.config(state=tk.DISABLED)
        self.progress_bar.config(maximum=len(self.video_files), value=0)

        # 开启后台线程防止界面卡死
        threading.Thread(target=self._process_batch, daemon=True).start()

    # ---------------- 后台批处理 ----------------
    def _process_batch(self):
        total = len(self.video_files)
        success = 0
        failed = []

        # 缩放滤镜
        if self.target_height == 0:
            scale_filter = "scale=-2:1080"
        else:
            scale_filter = f"scale=-2:{self.target_height}"

        for idx, file_path in enumerate(self.video_files):
            name = os.path.basename(file_path)

            # 更新 UI 状态
            self.root.after(0, lambda i=idx, t=total, n=name: self.info_label.config(
                text=f"⏳ 正在转码 ({i+1}/{t}): {n}"
            ))

            # 先输出到临时文件，成功后再覆盖原文件（失败不破坏原文件）
            tmp_path = os.path.join(CACHE_DIR, f"tmp_{uuid.uuid4().hex}.mp4")

            cmd = [
                "ffmpeg", "-i", file_path,
                "-vf", scale_filter,
                "-r", str(FIXED_FPS),
                "-b:v", self.video_bitrate,
                "-maxrate", self.video_bitrate,
                "-bufsize", self.video_bitrate,
                "-c:v", "libx264",
                "-preset", self.encoding_preset,
                "-c:a", "aac", "-b:a", "128k",   # 强制带上音频
                "-metadata:s:v", "rotate=0",      # 去除旋转标签，正确播放竖屏
                "-y", tmp_path
            ]

            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)

                # 用转码结果覆盖原文件（文件名、路径都不变）
                shutil.move(tmp_path, file_path)
                success += 1

            except subprocess.CalledProcessError as e:
                err = (e.stderr or "").strip().splitlines()
                print(f"❌ 转码失败 {file_path}: {err[-1] if err else e}")
                failed.append(file_path)
            except Exception as e:
                print(f"❌ 处理失败 {file_path}: {e}")
                failed.append(file_path)
            finally:
                # 清理可能残留的临时文件
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

            # 更新进度条
            self.root.after(0, lambda i=idx + 1: self.progress_bar.config(value=i))

        # 转码完成
        self.root.after(0, lambda: self._batch_done(success, failed))

    def _batch_done(self, success, failed):
        self.is_converting = False
        self.convert_btn.config(state=tk.NORMAL)

        if failed:
            self.info_label.config(
                text=f"⚠️ 完成：成功 {success} 个，失败 {len(failed)} 个（已覆盖原文件）"
            )
        else:
            self.info_label.config(
                text=f"✅ 全部 {success} 个视频转码完成，已按原文件名覆盖原视频！"
            )

    def on_closing(self):
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = BatchConverter(root)
    root.mainloop()