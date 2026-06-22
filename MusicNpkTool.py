import os
import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import wave
import hashlib
import multiprocessing
import concurrent.futures as cf
from typing import Iterable
from PySide6.QtWidgets import QProgressBar, QGridLayout, QTextEdit
from PySide6.QtGui import QTextCursor
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import numpy as np
from scipy import signal, ndimage

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QCheckBox, QLineEdit,
    QTableWidget, QTableWidgetItem, QHeaderView, QFileDialog, QMessageBox, QFrame, QSplitter, QToolTip, QTabWidget, QMenu
)
from PySide6.QtCore import Qt, Signal, QThread, QTimer, QRectF, QLineF, QEvent
from PySide6.QtGui import QPainter, QColor, QPen, QCursor, QShortcut, QKeySequence, QIcon

try:
    from pydnfex.npk import NPK
except Exception:
    NPK = None

try:
    import pyaudiowpatch as pyaudio_pwp
except Exception:
    pyaudio_pwp = None


APP_SETTINGS_FILE = "music_tool_settings.json"

class Settings:
    def __init__(self) -> None:
        self._data: dict = {}
        self.load()
    def load(self) -> None:
        if os.path.exists(APP_SETTINGS_FILE):
            with open(APP_SETTINGS_FILE, "r", encoding="utf-8") as f: self._data = json.load(f)
    def save(self) -> None:
        with open(APP_SETTINGS_FILE, "w", encoding="utf-8") as f: json.dump(self._data, f, ensure_ascii=False, indent=2)
    def get(self, key: str, default=None): return self._data.get(key, default)
    def set(self, key: str, value) -> None: self._data[key] = value; self.save()


@dataclass(frozen=True)
class SearchResult:
    score: int          # 现在为对齐的哈希频次
    npk_path: str
    ogg_name: str
    ogg_size: int
    duration: float


def _abs(path: str) -> str: return os.path.abspath(os.path.expanduser(path))

def _find_exe_nearby(name: str) -> Optional[str]:
    candidates = [
        os.path.join(os.getcwd(), name),
        os.path.join(os.path.dirname(_abs(__file__)), name),
        os.path.join(os.getcwd(), "bin", name),
        os.path.join(os.path.dirname(_abs(__file__)), "bin", name),
    ]
    for c in candidates:
        if os.path.isfile(c): return c
    return None

# 👇 新增这个工具函数，专门用来隐藏所有子进程的黑框
def get_hide_console_kwargs() -> dict:
    return {"creationflags": 0x08000000} if os.name == "nt" else {}

# 👇 替换原有的 _run_capture 函数
def _run_capture(cmd: list[str]) -> subprocess.CompletedProcess:
    # 增加 timeout=2 防止底层命令永远挂起导致线程死锁
    kwargs = {"capture_output": True, "text": True, "errors": "replace", "timeout": 2}
    kwargs.update(get_hide_console_kwargs()) 
    try:
        if os.name == "nt":
            try:
                kwargs["encoding"] = "utf-8"
                return subprocess.run(cmd, **kwargs)
            except:
                kwargs["encoding"] = "gbk"
                return subprocess.run(cmd, **kwargs)
        kwargs["encoding"] = "utf-8"
        return subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        # 如果卡死超时，返回一个空的伪造结果
        return subprocess.CompletedProcess(args=cmd, returncode=-1, stdout="", stderr="")

def get_ffmpeg_path() -> str: return _find_exe_nearby("ffmpeg.exe") or "ffmpeg"
def get_ffplay_path() -> str: return _find_exe_nearby("ffplay.exe") or "ffplay"

def list_pyaudio_loopback_devices() -> list[dict]:
    if pyaudio_pwp is None: return []
    devices = []
    try:
        with pyaudio_pwp.PyAudio() as p:
            for dev in p.get_loopback_device_info_generator():
                devices.append({
                    "index": dev["index"], "name": dev["name"],
                    "channels": dev["maxInputChannels"], "rate": int(dev["defaultSampleRate"]),
                })
    except Exception: pass
    return devices

def get_default_output_device_name() -> str:
    if pyaudio_pwp is None: return ""
    try:
        with pyaudio_pwp.PyAudio() as p:
            wasapi = p.get_host_api_info_by_type(pyaudio_pwp.paWASAPI)
            default_speakers = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
            return default_speakers["name"]
    except Exception: return ""

def _get_pids_by_name(exe_name: str) -> list[int]:
    cmd = ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"]
    proc = _run_capture(cmd)
    pids = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) < 2: continue
        name, pid_s = parts[0].strip('"'), parts[1].strip('"')
        if name.lower() == exe_name.lower():
            try: pids.append(int(pid_s))
            except: pass
    return pids

def find_dnf_process() -> tuple[bool, str, list[int]]:
    keywords = ["地下城与勇士", "创新世纪", "dnf", "dungeon fighter"]
    proc = _run_capture(["tasklist", "/V", "/FO", "CSV", "/NH"])
    rows = list(csv.reader((proc.stdout or "").splitlines())) if proc.stdout else []
    hits = []
    for r in rows:
        if len(r) < 9: continue
        image_name, pid_s, window_title = (r[0] or "").strip(), (r[1] or "").strip(), (r[8] or "").strip()
        try: pid = int(pid_s)
        except: continue
        hay = f"{image_name} {window_title}".lower()
        if any(k in hay for k in [k.lower() for k in keywords]):
            hits.append((image_name, pid, window_title))
    if not hits:
        for exe in ["DNF.exe", "dnf.exe"]:
            pids = _get_pids_by_name(exe)
            if pids: return True, exe, pids
        return False, "未检测到", []
    image_name, pid, title = hits[0]
    return True, title if title else image_name, [pid]

def bring_window_to_front_by_pids(pids: list[int]) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
        pid_set = set(int(x) for x in pids if int(x) > 0)
        if not pid_set: return False

        user32, kernel32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        found_hwnd = wintypes.HWND(0)

        def callback(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4): return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) in pid_set:
                nonlocal found_hwnd
                found_hwnd = hwnd
                return False
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        if not found_hwnd: return False

        user32.ShowWindow(found_hwnd, 9)
        fg = user32.GetForegroundWindow()
        fg_tid, target_tid = user32.GetWindowThreadProcessId(fg, 0), user32.GetWindowThreadProcessId(found_hwnd, 0)
        cur_tid = kernel32.GetCurrentThreadId()
        
        user32.AttachThreadInput(cur_tid, fg_tid, True)
        user32.AttachThreadInput(cur_tid, target_tid, True)
        user32.SetForegroundWindow(found_hwnd)
        user32.AttachThreadInput(cur_tid, target_tid, False)
        user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except: return False

# 👇 用这段全新的万能解码引擎，替换掉原本死板的 _decode_wav 函数 👇
def _decode_wav(path: str) -> tuple[np.ndarray, int]:
    """
    万能媒体解码器：借助 FFmpeg，瞬间将任意格式 (MP3/WAV/FLAC/MP4) 
    静默解压为标准的 22050Hz 单声道 Float32 内存数组，完美供声卡食用。
    """
    ffmpeg_exe = get_ffmpeg_path()
    cmd = [
        ffmpeg_exe, "-hide_banner", "-loglevel", "error",
        "-i", path,
        "-vn", "-ac", "1", "-ar", "22050", "-f", "f32le", "pipe:1"
    ]
    # 利用管道直连内存，绝不产生多余的临时文件
    proc = subprocess.run(cmd, capture_output=True, **get_hide_console_kwargs())
    
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"无法解析该文件，请确认格式是否损坏: {path}")
        
    data = np.frombuffer(proc.stdout, dtype="<f4")
    return data, 22050

def _decode_ogg_to_wav(ffmpeg_path: str, ogg_bytes: bytes, out_wav: str, sample_rate: int = 44100) -> None:
    cmd = [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", out_wav]
    proc = subprocess.run(cmd, input=ogg_bytes, capture_output=True, **get_hide_console_kwargs())
    if proc.returncode != 0: raise RuntimeError("ffmpeg ogg->wav failed")

# ==================== Shazam 核心算法 ====================
def get_2d_peaks(arr2d, neighborhood_size=15, amp_min_percentile=75):
    local_max = ndimage.maximum_filter(arr2d, size=neighborhood_size) == arr2d
    background = (arr2d == 0)
    eroded_background = ndimage.binary_erosion(background, structure=np.ones((1,1)))
    detected_peaks = local_max ^ eroded_background
    amps = arr2d[detected_peaks]
    if amps.size == 0: return np.array([]), np.array([])
    amp_min = np.percentile(amps, amp_min_percentile)
    freqs, times = np.where(detected_peaks & (arr2d > amp_min))
    return freqs, times

def generate_hashes(freqs, times, fan_value=15):
    sort_idx = np.argsort(times)
    freqs, times = freqs[sort_idx], times[sort_idx]
    hashes = []
    num_peaks = len(freqs)
    for i in range(num_peaks):
        f1, t1 = freqs[i], times[i]
        for j in range(1, fan_value + 1):
            if i + j < num_peaks:
                f2, t2 = freqs[i + j], times[i + j]
                t_delta = t2 - t1
                if 1 <= t_delta <= 100:
                    h = ((int(f1) & 0x1FF) << 23) | ((int(f2) & 0x1FF) << 14) | (int(t_delta) & 0x3FFF)
                    hashes.append((h, int(t1)))
    return hashes

def fingerprint_audio_shazam(samples: np.ndarray, sample_rate: int, fan_value=15, neighborhood=15):
    if samples.size == 0: return []
    y = samples.astype(np.float32)
    y = y - np.mean(y)
    peak = np.max(np.abs(y))
    if peak > 0: y = y / peak
    f, t, Sxx = signal.spectrogram(y, fs=sample_rate, nperseg=1024, noverlap=512, nfft=1024)
    Sxx_log = 10 * np.log10(np.maximum(Sxx, 1e-10))
    freqs, times = get_2d_peaks(Sxx_log, neighborhood_size=neighborhood)
    return generate_hashes(freqs, times, fan_value=fan_value)

def _load_metadata_sqlite(path: str) -> dict:
    """仅加载歌曲的元数据字典，完全不需要在内存中维持特征矩阵，极大降低内存占用"""
    conn = sqlite3.connect(path)
    cur = conn.execute("SELECT id, npk_path, ogg_name, ogg_size, duration FROM songs")
    meta = {}
    for r in cur:
        meta[r[0]] = (str(r[1]), str(r[2]), int(r[3]), float(r[4]))
    conn.close()
    if not meta: raise RuntimeError("数据库为空，请先用 Trainer 训练！")
    return meta

# ==================== GUI 组件与线程 ====================

# ==================== GUI 组件与线程 ====================

class WaveformWidget(QWidget):
    selectionChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(180)
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
        
        self.samples = None
        self.sample_rate = 0
        self.duration = 0.0
        
        # 视图范围 (基于采样点索引)
        self.view_start = 0
        self.view_end = 0
        
        # 选区范围 (基于采样点索引，而不是屏幕像素，这样缩放时选区才会跟随)
        self.sel_start = None
        self.sel_end = None
        
        # 播放头 (基于秒)
        self.playhead_time = None
        
        self._lines = []

    def has_audio(self) -> bool:
        return self.samples is not None and self.samples.size > 0 and self.sample_rate > 0

    def set_audio(self, samples: np.ndarray, sample_rate: int):
        self.samples = samples.astype(np.float32) if samples is not None else None
        self.sample_rate = int(sample_rate)
        self.duration = float(self.samples.size) / float(self.sample_rate) if self.has_audio() else 0.0
        
        self.sel_start = self.sel_end = None
        self.playhead_time = None
        
        # 初始加载时，视口为全段音频
        if self.has_audio():
            self.view_start = 0
            self.view_end = self.samples.size
        else:
            self.view_start = self.view_end = 0
            
        self._build_waveform()
        self.update()
        self.selectionChanged.emit()

    # --- 坐标系转换：屏幕像素 X 与底层采样点互转 ---
    def x_to_sample(self, x: float) -> int:
        if not self.has_audio(): return 0
        w = max(self.width(), 1)
        ratio = max(0.0, min(1.0, x / w))
        view_len = self.view_end - self.view_start
        return int(self.view_start + ratio * view_len)

    def sample_to_x(self, sample: int) -> float:
        if not self.has_audio(): return -1.0
        view_len = self.view_end - self.view_start
        if view_len <= 0: return -1.0
        w = self.width()
        return ((sample - self.view_start) / view_len) * w

    def time_to_x(self, t: float) -> float:
        sample = int(t * self.sample_rate)
        return self.sample_to_x(sample)

    # --- 波形构建与渲染 ---
    def _build_waveform(self):
        self._lines.clear()
        if not self.has_audio(): return
        
        # 防御性边界检查
        self.view_start = max(0, min(self.view_start, self.samples.size - 1))
        # 最大放大到一小段 100 个采样点，防止除0错误
        self.view_end = max(self.view_start + 100, min(self.view_end, self.samples.size)) 
        
        w, h = self.width(), self.height()
        view_samples = self.samples[self.view_start : self.view_end]
        if view_samples.size == 0: return
        
        # 渲染粒度：横向切成 2000 块，提升高保真显示效果
        bins = min(max(w, 50), 2000)
        idx = np.linspace(0, view_samples.size, num=bins + 1, dtype=np.int64)
        
        mid = h / 2.0
        amp = h * 0.42
        x_scale = w / float(bins - 1) if bins > 1 else 1.0

        for i in range(bins):
            a, b = int(idx[i]), int(idx[i + 1])
            if b <= a:
                v = float(view_samples[a]) if 0 <= a < view_samples.size else 0.0
                min_v = max_v = v
            else:
                seg = view_samples[a:b]
                min_v, max_v = float(np.min(seg)), float(np.max(seg))
            x = i * x_scale
            self._lines.append(QLineF(x, mid - max_v * amp, x, mid - min_v * amp))

    def resizeEvent(self, event):
        self._build_waveform()
        super().resizeEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0f1216"))

        if self._lines:
            painter.setPen(QPen(QColor("#6aa7ff"), 1))
            painter.drawLines(self._lines)

        # 绘制蓝色透明选区
        if self.sel_start is not None and self.sel_end is not None:
            s0, s1 = min(self.sel_start, self.sel_end), max(self.sel_start, self.sel_end)
            x0, x1 = self.sample_to_x(s0), self.sample_to_x(s1)
            # 只有当选区与当前可视范围有交集时才绘制
            if x1 > 0 and x0 < self.width(): 
                draw_x0 = max(0.0, x0)
                draw_x1 = min(float(self.width()), x1)
                if draw_x1 - draw_x0 > 0:
                    painter.fillRect(QRectF(draw_x0, 0, draw_x1 - draw_x0, self.height()), QColor(122, 162, 255, 51))

        # 绘制红色播放头
        if self.playhead_time is not None:
            x = self.time_to_x(self.playhead_time)
            # 只在视野内绘制播放头
            if 0 <= x <= self.width():
                painter.setPen(QPen(QColor("#ff5252"), 2))
                painter.drawLine(QLineF(x, 0, x, self.height()))

    # --- 鼠标框选事件 ---
    def mousePressEvent(self, event):
        if not self.has_audio(): return
        sample = self.x_to_sample(event.position().x())
        self.sel_start = self.sel_end = sample
        self.update()
        self.selectionChanged.emit()

    def mouseMoveEvent(self, event):
        if not self.has_audio() or self.sel_start is None: return
        sample = self.x_to_sample(event.position().x())
        self.sel_end = max(0, min(self.samples.size, sample))
        self.update()
        self.selectionChanged.emit()

    # --- 滚轮缩放与平移核心逻辑 (Audacity-like) ---
    def wheelEvent(self, event):
        if not self.has_audio(): return
        
        modifiers = QApplication.keyboardModifiers()
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta == 0: return
        
        # 1. Ctrl + 滚轮 = 以鼠标位置为中心缩放
        if modifiers == Qt.KeyboardModifier.ControlModifier:
            mouse_x = event.position().x()
            anchor_sample = self.x_to_sample(mouse_x) # 锁定鼠标指向的底层音频点
            
            # zoom_factor 小于1是放大波形，大于1是缩小波形
            zoom_factor = 0.8 if delta > 0 else 1.25 
            
            view_len = self.view_end - self.view_start
            new_view_len = int(view_len * zoom_factor)
            
            # 限制极值：最少看 0.05 秒，最多看全段
            min_len = int(self.sample_rate * 0.05)
            if new_view_len < min_len: new_view_len = min_len
            if new_view_len > self.samples.size: new_view_len = self.samples.size
            
            # 计算新视口的起始位置，保证鼠标锚点不动
            ratio = mouse_x / max(self.width(), 1)
            new_start = int(anchor_sample - new_view_len * ratio)
            new_end = new_start + new_view_len
            
            # 左右边缘碰壁修正
            if new_start < 0:
                new_start = 0
                new_end = min(new_view_len, self.samples.size)
            if new_end > self.samples.size:
                new_end = self.samples.size
                new_start = max(0, self.samples.size - new_view_len)
                
            self.view_start, self.view_end = new_start, new_end
            self._build_waveform()
            self.update()
            
        # 2. 普通滚轮 或 Shift+滚轮 = 左右平移时间轴
        else:
            view_len = self.view_end - self.view_start
            # 每次滚动平移当前视野的 10%
            shift_samples = int(view_len * 0.1) * (-1 if delta > 0 else 1)
            
            new_start = self.view_start + shift_samples
            new_end = self.view_end + shift_samples
            
            # 左右边缘碰壁修正
            if new_start < 0:
                new_start = 0
                new_end = view_len
            if new_end > self.samples.size:
                new_end = self.samples.size
                new_start = self.samples.size - view_len
                
            if new_start != self.view_start:
                self.view_start, self.view_end = new_start, new_end
                self._build_waveform()
                self.update()
        
        event.accept()

    # --- 外部接口 ---
    def get_selection_seconds(self) -> Optional[tuple[float, float]]:
        if not self.has_audio() or self.sel_start is None or self.sel_end is None: return None
        s0, s1 = min(self.sel_start, self.sel_end), max(self.sel_start, self.sel_end)
        if s1 - s0 < 2: return None
        t0, t1 = s0 / self.sample_rate, s1 / self.sample_rate
        if t1 - t0 <= 0.01: return None
        return float(t0), float(t1)

    def get_selection_samples(self) -> Optional[np.ndarray]:
        if not self.has_audio() or self.sel_start is None or self.sel_end is None: return None
        s0, s1 = min(self.sel_start, self.sel_end), max(self.sel_start, self.sel_end)
        return self.samples[s0:s1] if s1 > s0 else None

# 👇 替换原有的 DnfMonitorThread 类的 run 方法
class DnfMonitorThread(QThread):
    status_updated = Signal(bool, str, list)
    def run(self):
        last_slow = 0.0
        while not self.isInterruptionRequested():
            now = time.time()
            pids = _get_pids_by_name("DNF.exe")
            if pids: found, label = True, "DNF.exe"
            else:
                if (now - last_slow) > 5.0:
                    last_slow = now
                    found, label, pids = find_dnf_process()
                else: found, label, pids = False, "未检测到", []
            
            if self.isInterruptionRequested(): break
            self.status_updated.emit(found, label, pids)
            
            # 将 1秒 的大睡眠切分成 10个 0.1秒 的小睡眠，实现瞬间响应中断！
            for _ in range(10):
                if self.isInterruptionRequested(): return
                time.sleep(0.1)

class IdentifyWorker(QThread):
    finished = Signal(list)
    error = Signal(str)

    def __init__(self, samples, sr, db_path, index_meta, topn, thresh):
        super().__init__()
        self.samples, self.sr = samples, sr
        self.db_path = db_path
        self.index_meta = index_meta
        self.topn, self.thresh = topn, thresh  # thresh 在这里表示最小哈希匹配个数 (如 10)

    def run(self):
        try:
            # 1. 对音频片段提取 Shazam 组合哈希
            query_hashes = fingerprint_audio_shazam(self.samples, sample_rate=self.sr)
            if not query_hashes:
                self.finished.emit([])
                return

            hash_dict = defaultdict(list)
            for h, t in query_hashes:
                hash_dict[h].append(t)
            unique_hashes = list(hash_dict.keys())

            conn = sqlite3.connect(self.db_path)
            # 2. 从数据库查询命中的哈希对
            matches_per_song = defaultdict(lambda: defaultdict(int))
            chunk_size = 900 # 规避 SQLite 的 IN 子句限制
            
            for i in range(0, len(unique_hashes), chunk_size):
                chunk = unique_hashes[i:i+chunk_size]
                placeholders = ','.join('?' * len(chunk))
                cur = conn.execute(f"SELECT hash, offset, song_id FROM hashes WHERE hash IN ({placeholders})", chunk)
                
                # 3. 对命中结果计算时间差 Delta
                for db_hash, db_offset, song_id in cur:
                    for query_offset in hash_dict[db_hash]:
                        delta = db_offset - query_offset
                        matches_per_song[song_id][delta] += 1

            conn.close()

            # 4. 基于对齐的直方图统计打分
            res = []
            for song_id, deltas in matches_per_song.items():
                if not deltas: continue
                # 最强对齐的频次作为本首歌的最终得分
                best_match_count = max(deltas.values())
                
                # 若低于最小哈希对齐数，说明是随机重合的噪音
                if best_match_count < self.thresh:
                    continue
                    
                if song_id in self.index_meta:
                    npk_path, ogg_name, ogg_size, db_duration = self.index_meta[song_id]
                    res.append(SearchResult(best_match_count, npk_path, ogg_name, ogg_size, db_duration))

            # 排序返回
            res.sort(key=lambda x: x.score, reverse=True)
            self.finished.emit(res[:self.topn])
            
        except Exception as e:
            self.error.emit(str(e))

class DecodeAudioWorker(QThread):
    finished = Signal(object, int)
    error = Signal(str)
    
    def __init__(self, path, ffmpeg_path): 
        super().__init__()
        self.path = path
        self.ffmpeg_path = ffmpeg_path
        
    def run(self):
        try:
            # 借助 FFmpeg 将任何音频 (mp3/wav/ogg) 极速解码并重采样为 Shazam 算法需要的 22050Hz 单声道数据
            cmd = [
                self.ffmpeg_path, "-hide_banner", "-loglevel", "error",
                "-i", self.path,
                "-vn", "-ac", "1", "-ar", "22050", "-f", "f32le", "pipe:1"
            ]
            proc = subprocess.run(cmd, capture_output=True, **get_hide_console_kwargs())
            if proc.returncode != 0:
                raise RuntimeError("音频解码失败，请确认文件格式！")
            if not proc.stdout:
                raise RuntimeError("未能提取到音频数据")
                
            samples = np.frombuffer(proc.stdout, dtype="<f4")
            self.finished.emit(samples, 22050)
        except Exception as e: 
            self.error.emit(str(e))

class LoadIndexWorker(QThread):
    # 将原来的 Signal(object, dict) 改为 Signal(object, object)
    finished = Signal(object, object)  
    error = Signal(str)
    
    def __init__(self, path): 
        super().__init__()
        self.path = path
        
    def run(self):
        try: 
            meta = _load_metadata_sqlite(self.path)
            self.finished.emit(self.path, meta)
        except Exception as e: 
            self.error.emit(str(e))

def _make_npk_key() -> bytes:
    """生成官方标准 256 字节异或密钥"""
    base = b"puchikon@neople dungeon and fighter "
    key = bytearray(256)
    key[:len(base)] = base
    pad = b"DNF"
    i = len(base)
    while i < 255:
        key[i] = pad[(i - len(base)) % 3]
        i += 1
    key[255] = 0x00
    return bytes(key)

class BuildNpkWorker(QThread):
    progress = Signal(str)
    finished = Signal(bool, str)
    
    # 初始化类级别的密钥，避免重复计算
    _KEY = _make_npk_key()
    
    def __init__(self, items, out_path, ffmpeg_path):
        super().__init__()
        self.items = items      # 字典: {原始 ogg 路径: 用户本地 mp3/wav 路径}
        self.out_path = out_path
        self.ffmpeg_path = ffmpeg_path

    @classmethod
    def encrypt_npk_filename(cls, internal_path: str) -> bytes:
        """
        【官方完美复刻版】
        使用真实密钥基、DNF尾部填充，并全段异或加密
        """
        raw = bytearray(256)
        name_bytes = internal_path.encode('gbk', errors='ignore')
        if len(name_bytes) > 255:
            raise ValueError(f"文件名过长: {internal_path}")
            
        raw[:len(name_bytes)] = name_bytes
        for i in range(256):
            raw[i] ^= cls._KEY[i]
            
        return bytes(raw)
        
    def run(self):
        import struct
        import hashlib
        
        temp_dir = tempfile.mkdtemp()
        converted_files = []
        try:
            # 1. 遍历并使用 FFmpeg 静默转码为 OGG Vorbis
            total = len(self.items)
            for i, (ogg_name, local_path) in enumerate(self.items.items()):
                self.progress.emit(f"正在转码音频 {i+1}/{total}...")
                out_ogg = os.path.join(temp_dir, f"temp_{i}.ogg")
                
                # 强制转换为 DNF 标准的 OGG Vorbis 格式 (44100Hz)
                cmd = [
                    self.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", local_path, "-c:a", "libvorbis", "-q:a", "5", "-ar", "44100", out_ogg
                ]
                proc = subprocess.run(cmd, capture_output=True, **get_hide_console_kwargs())
                if proc.returncode != 0: 
                    raise RuntimeError(f"音频转码失败: {os.path.basename(local_path)}")
                converted_files.append((ogg_name, out_ogg))
                
            # 2. 【核心重构】原生构建官方加密版 NPK 文件
            self.progress.emit("转码完成，正在原生构建 NPK 补丁文件...")
            
            magic = b"NeoplePack_Bill\x00"
            file_count = len(converted_files)
            
            # 计算第一个音频数据写入的初始偏移量
            # 头部(16) + 数量(4) + NPK哈希(32) + 索引表(264 * 数量) = 52 + 264 * count
            current_offset = 52 + (264 * file_count)
            
            index_entries = bytearray()
            files_data = []
            
            # 收集文件数据并构建索引表
            for ogg_name, temp_ogg in converted_files:
                with open(temp_ogg, "rb") as f:
                    data = f.read()
                    
                size = len(data)
                enc_name = self.encrypt_npk_filename(ogg_name)
                
                # 压入索引：偏移量(4字节小端) + 大小(4字节小端) + 路径(256字节)
                entry = struct.pack("<II", current_offset, size) + enc_name
                index_entries.extend(entry)
                
                files_data.append(data)
                current_offset += size

            # 组装并一次性写入最终的 NPK 文件
            with open(self.out_path, "wb") as f:
                # 拼接 Hash 前需要校验的头部与索引数据区
                header = magic + struct.pack("<I", file_count) + index_entries
                f.write(header)
                
                # 官方特有的 17 字节对齐截断 SHA256 哈希算法
                trim = (len(header) // 17) * 17
                hashed = hashlib.sha256(header[:trim]).digest()
                f.write(hashed)
                
                # 顺序写入真实音频数据
                for data in files_data:
                    f.write(data)                          
                    
            self.finished.emit(True, self.out_path)
            
        except Exception as e:
            self.finished.emit(False, str(e))
        finally:
            import shutil
            try: shutil.rmtree(temp_dir)
            except: pass
# 👆👆👆 新增结束 👆👆👆
# ==================== 自定义秒显 ToolTip 组件 ====================
class InstantToolTipLabel(QLabel):
    def enterEvent(self, event):
        # 鼠标进入时，强制瞬间在鼠标当前位置弹出提示
        QToolTip.showText(event.globalPosition().toPoint(), self.toolTip(), self)
        super().enterEvent(event)
        
    def leaveEvent(self, event):
        # 鼠标移出时，强制瞬间隐藏
        QToolTip.hideText()
        super().leaveEvent(event)
# ===============================================================
# ==================== Trainer 核心算法与常量 ====================
FIXED_SAMPLE_RATE = 22050
FIXED_FAN_VALUE = 15
FIXED_NEIGHBORHOOD_SIZE = 15

@dataclass(frozen=True)
class TrainerConfig:
    ffmpeg_path: str
    npk_dir: str
    out_index: str
    workers: int

def _ensure_db(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS npk_files (
            npk_path TEXT PRIMARY KEY, file_size INTEGER NOT NULL,
            mtime REAL NOT NULL, ogg_list_hash TEXT NOT NULL, updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS songs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            npk_path TEXT NOT NULL,
            ogg_name TEXT NOT NULL,
            ogg_size INTEGER NOT NULL,
            duration REAL NOT NULL,
            UNIQUE(npk_path, ogg_name)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hashes (
            hash INTEGER NOT NULL,
            offset INTEGER NOT NULL,
            song_id INTEGER NOT NULL,
            FOREIGN KEY(song_id) REFERENCES songs(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hash ON hashes(hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_song_id ON hashes(song_id)")
    conn.commit()

def _iter_npk_files(root_dir: str, recursive: bool) -> Iterable[str]:
    root_dir = os.path.abspath(os.path.expanduser(root_dir))
    if os.path.isfile(root_dir) and root_dir.lower().endswith(".npk"):
        yield root_dir
        return
    if not os.path.isdir(root_dir): return
    if recursive:
        for dirpath, _, filenames in os.walk(root_dir):
            for fn in filenames:
                if fn.lower().endswith(".npk"): yield os.path.join(dirpath, fn)
    else:
        for fn in os.listdir(root_dir):
            if fn.lower().endswith(".npk"): yield os.path.join(root_dir, fn)

def _decode_ogg_to_f32mono(ffmpeg_path: str, ogg_bytes: bytes, sample_rate: int) -> np.ndarray:
    cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "pipe:1"
    ]
    proc = subprocess.run(cmd, input=ogg_bytes, capture_output=True, **get_hide_console_kwargs())
    if proc.returncode != 0: raise RuntimeError("ffmpeg decode failed")
    if not proc.stdout: return np.zeros((0,), dtype=np.float32)
    return np.frombuffer(proc.stdout, dtype="<f4")

def _fingerprint_ogg_job(ffmpeg_path: str, ogg_name: str, ogg_bytes: bytes):
    samples = _decode_ogg_to_f32mono(ffmpeg_path, ogg_bytes, FIXED_SAMPLE_RATE)
    duration = float(samples.size) / float(FIXED_SAMPLE_RATE) if samples.size else 0.0
    # 复用已经在文件里定义好的 fingerprint_audio_shazam
    hash_pairs = fingerprint_audio_shazam(samples, FIXED_SAMPLE_RATE, FIXED_FAN_VALUE, FIXED_NEIGHBORHOOD_SIZE)
    return ogg_name, len(ogg_bytes), duration, hash_pairs

def _hash_ogg_list(names: list[str]) -> str:
    return hashlib.sha1("\n".join(sorted(names)).encode("utf-8", errors="ignore")).hexdigest()

def _get_npk_meta(abs_path: str) -> tuple[int, float]:
    st = os.stat(abs_path)
    return int(st.st_size), float(st.st_mtime)

class TrainerWorker(QThread):
    log_sig = Signal(str)
    progress_sig = Signal(int, int)
    finished_sig = Signal(int, int, int)
    error_sig = Signal(str)

    def __init__(self, cfg: TrainerConfig):
        super().__init__()
        self.cfg = cfg

    def run(self):
        if NPK is None:
            self.error_sig.emit("缺少 pydnfex 库，无法解析 NPK。")
            return
            
        try:
            os.makedirs(os.path.dirname(self.cfg.out_index) or os.getcwd(), exist_ok=True)
            conn = sqlite3.connect(self.cfg.out_index)
            _ensure_db(conn)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")

            npk_paths = list(_iter_npk_files(self.cfg.npk_dir, True))
            if not npk_paths:
                self.error_sig.emit("未找到任何 .npk 文件")
                return

            total_files = len(npk_paths)
            self.log_sig.emit(f"找到 {total_files} 个 NPK 文件，开始处理...")
            self.progress_sig.emit(0, total_files)

            t_ins, t_upd, t_del = 0, 0, 0

            for i, abs_path in enumerate(npk_paths, start=1):
                if self.isInterruptionRequested():
                    self.log_sig.emit("已收到停止请求，正在中止任务...")
                    break
                
                rel_path = os.path.relpath(abs_path, self.cfg.npk_dir).replace('\\', '/')
                try:
                    ins, upd, dele = self.process_single_npk(conn, abs_path, rel_path)
                    conn.commit()
                    t_ins += ins; t_upd += upd; t_del += dele
                    self.log_sig.emit(f"[{i}/{total_files}] {rel_path}: +{ins} ~{upd} -{dele}")
                except Exception as e:
                    conn.rollback()
                    self.log_sig.emit(f"[{i}/{total_files}] ⚠️ 跳过 {rel_path}: {str(e)}")

                self.progress_sig.emit(i, total_files)

            conn.close()
            self.finished_sig.emit(t_ins, t_upd, t_del)

        except Exception as e:
            self.error_sig.emit(f"严重错误: {str(e)}")

    def process_single_npk(self, conn, abs_path, rel_path):
        file_size, mtime = _get_npk_meta(abs_path)
        with open(abs_path, "rb") as f:
            npk = NPK.open(f)
            npk.load_all()
            ogg_files = [x for x in npk.files if str(x.name).lower().endswith(".ogg")]
            ogg_names = [str(x.name) for x in ogg_files]
            ogg_list_hash = _hash_ogg_list(ogg_names)

            row = conn.execute("SELECT file_size, mtime, ogg_list_hash FROM npk_files WHERE npk_path=?", (rel_path,)).fetchone()
            cnt = conn.execute("SELECT COUNT(1) FROM songs WHERE npk_path=?", (rel_path,)).fetchone()
            
            need_process = True
            if row and cnt and int(cnt[0]) > 0:
                if int(row[0]) == file_size and float(row[1]) == mtime and str(row[2]) == ogg_list_hash:
                    need_process = False

            if not need_process:
                return 0, 0, 0

            keep_names = set(ogg_names)
            rows = conn.execute("SELECT id, ogg_name FROM songs WHERE npk_path=?", (rel_path,)).fetchall()
            to_delete_ids = [r[0] for r in rows if r[1] not in keep_names]
            if to_delete_ids:
                conn.executemany("DELETE FROM songs WHERE id=?", [(i,) for i in to_delete_ids])

            existing_sizes = {str(n): (int(sid), int(sz)) for sid, n, sz in conn.execute("SELECT id, ogg_name, ogg_size FROM songs WHERE npk_path=?", (rel_path,)).fetchall()}
            
            inserted = updated = 0
            now = time.time()
            work_items = []
            
            for ogg in ogg_files:
                if self.isInterruptionRequested(): break
                ogg_name = str(ogg.name)
                ogg_bytes = bytes(ogg.data)
                ogg_size = len(ogg_bytes)
                if ogg_name in existing_sizes and existing_sizes[ogg_name][1] == ogg_size: continue
                work_items.append((ogg_name, ogg_bytes))

            results = []
            workers = int(self.cfg.workers) if self.cfg.workers else 1
            if workers > 1 and len(work_items) > 1:
                mp_ctx = multiprocessing.get_context("spawn")
                with cf.ProcessPoolExecutor(max_workers=workers, mp_context=mp_ctx) as ex:
                    futs = [ex.submit(_fingerprint_ogg_job, self.cfg.ffmpeg_path, n, b) for n, b in work_items]
                    for fut in cf.as_completed(futs):
                        if self.isInterruptionRequested():
                            ex.shutdown(cancel_futures=True)
                            break
                        results.append(fut.result())
            else:
                for n, b in work_items:
                    if self.isInterruptionRequested(): break
                    results.append(_fingerprint_ogg_job(self.cfg.ffmpeg_path, n, b))

            for ogg_name, ogg_size, duration, hash_pairs in results:
                if ogg_name in existing_sizes:
                    song_id = existing_sizes[ogg_name][0]
                    conn.execute("UPDATE songs SET ogg_size=?, duration=? WHERE id=?", (ogg_size, duration, song_id))
                    conn.execute("DELETE FROM hashes WHERE song_id=?", (song_id,))
                    updated += 1
                else:
                    cur = conn.execute("INSERT INTO songs (npk_path, ogg_name, ogg_size, duration) VALUES (?, ?, ?, ?)", (rel_path, ogg_name, ogg_size, duration))
                    song_id = cur.lastrowid
                    inserted += 1

                if hash_pairs:
                    hash_records = [(h, offset, song_id) for h, offset in hash_pairs]
                    conn.executemany("INSERT INTO hashes (hash, offset, song_id) VALUES (?, ?, ?)", hash_records)

            conn.execute("""
                INSERT INTO npk_files (npk_path, file_size, mtime, ogg_list_hash, updated_at) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(npk_path) DO UPDATE SET file_size=excluded.file_size, mtime=excluded.mtime, ogg_list_hash=excluded.ogg_list_hash, updated_at=excluded.updated_at
            """, (rel_path, file_size, mtime, ogg_list_hash, now))

            return inserted, updated, len(to_delete_ids)
            
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("dnf.music.tool.v1")
        except Exception:
            pass
        self.settings = Settings()
        self.ffmpeg_path = get_ffmpeg_path()
        self.ffplay_path = get_ffplay_path()
        self.game_pids = []
        self.record_device = ""
        self.record_backend = ""
        self.record_proc = self.play_proc = None
        self.pa_instance = self.pa_stream = None
        self.pa_frames = []; self.pa_recording = False; self._record_thread = None

        # 主界面音频
        self.current_wav_path = None
        # 制作舱切片台音频
        self.rep_current_media_path = None
        # 记录当前哪个波形在播放
        self.active_waveform = None
        self.play_stream = None
        self.play_audio_data = None
        self.play_current_frame = 0
        self.play_end_frame = 0
        self.play_sr = 22050

        self.index_path = None
        self.index_meta = {}
        self._npk_cache = {}
        self._wav_cache = {}

        self.init_ui()
        self.init_workers()
        self.scan_devices()
        last_index_path = self.settings.get("last_index_path")
        if last_index_path and os.path.exists(last_index_path):
            self.lbl_status.setText("正在自动加载上次的索引...")
            self.btn_import.setEnabled(False)
            self.idx_worker = LoadIndexWorker(last_index_path)
            self.idx_worker.finished.connect(self.on_index_loaded)
            self.idx_worker.error.connect(lambda e: self.show_msg(f"自动加载失败: {e}"))
            self.idx_worker.start()

    def init_ui(self):
        self.setWindowTitle("DNF Music NPK Detect Tool")
        self.setWindowIcon(QIcon("icon.ico")) 
        self.resize(1200, 820)
        self.setStyleSheet("""
            QWidget { background-color: #0b0f14; color: #e5e7eb; font-family: 'Segoe UI'; }
            QPushButton { background-color: #1f2937; border: 1px solid #374151; padding: 6px 12px; border-radius: 4px; }
            QPushButton:hover { background-color: #374151; }
            QPushButton:disabled { background-color: #111827; color: #6b7280; border: 1px solid #1f2937; }
            QPushButton#primary { background-color: #0284c7; border: none; }
            QPushButton#primary:hover { background-color: #0369a1; }
            QPushButton#primary:disabled { background-color: #0c4a6e; color: #7dd3fc; }
            QComboBox, QLineEdit { background-color: #1f2937; border: 1px solid #374151; padding: 4px; border-radius: 4px; }
            QTableWidget { background-color: #12181f; alternate-background-color: #1a222c; border: 1px solid #1f2937; gridline-color: #374151; }
            QHeaderView::section { background-color: #1f2a33; padding: 4px; border: 1px solid #374151; font-weight: bold; }
            QFrame#card { background-color: #0f141a; border-radius: 8px; border: 1px solid #1f2937; }
            QToolTip { background-color: #1f2937; color: #f3f4f6; border: 1px solid #38bdf8; border-radius: 4px; padding: 6px; font-size: 13px; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        top_bar = QFrame(); top_bar.setObjectName("card")
        top_layout = QHBoxLayout(top_bar)
        title_lbl = QLabel("🎵 DNF Music NPK Detect Tool"); title_lbl.setStyleSheet("font-size: 16px; font-weight: bold;")
        self.dnf_lbl = QLabel("游戏: 未检测到"); self.dnf_lbl.setStyleSheet("color: #e74c3c; font-weight: bold;")
        self.cb_devices = QComboBox(); self.cb_devices.setMinimumWidth(300); self.cb_devices.currentIndexChanged.connect(self.on_device_changed)
        self.chk_save = QCheckBox("保存录音到 ./recordings"); self.chk_save.setChecked(self.settings.get("save_recording", True)); self.chk_save.toggled.connect(lambda c: self.settings.set("save_recording", c))

        top_layout.addWidget(title_lbl); top_layout.addSpacing(20); top_layout.addWidget(self.dnf_lbl); top_layout.addStretch()
        top_layout.addWidget(QLabel("回录设备:")); top_layout.addWidget(self.cb_devices); top_layout.addWidget(self.chk_save)
        main_layout.addWidget(top_bar)

        track_card = QFrame(); track_card.setObjectName("card")
        track_layout = QVBoxLayout(track_card)
        btn_layout = QHBoxLayout()
        self.btn_rec_start = QPushButton("开始录制"); self.btn_rec_start.setObjectName("primary")
        self.btn_rec_stop = QPushButton("停止录制"); self.btn_rec_stop.setEnabled(False)
        self.btn_import_audio = QPushButton("导入本地音频")
        self.btn_import_audio.clicked.connect(self.import_audio_file)
        self.btn_play_all = QPushButton("播放全段"); self.btn_play_all.setEnabled(False)
        self.btn_play_sel = QPushButton("播放选区"); self.btn_play_sel.setEnabled(False)
        self.btn_play_stop = QPushButton("停止播放"); self.btn_play_stop.setEnabled(False)
        
        self.btn_rec_start.clicked.connect(self.start_recording); self.btn_rec_stop.clicked.connect(self.stop_recording)
        self.btn_play_all.clicked.connect(self.play_all); self.btn_play_sel.clicked.connect(self.play_selection); self.btn_play_stop.clicked.connect(self.stop_play)

        btn_layout.addWidget(self.btn_rec_start)
        btn_layout.addWidget(self.btn_rec_stop)
        btn_layout.addWidget(self.btn_import_audio) # <--- 把导入按钮加进去
        btn_layout.addSpacing(20)
        btn_layout.addWidget(self.btn_play_all); btn_layout.addWidget(self.btn_play_sel); btn_layout.addWidget(self.btn_play_stop); btn_layout.addStretch()
        
        info_layout = QHBoxLayout()
        self.lbl_record_path = QLabel("录音文件: -"); self.lbl_record_path.setStyleSheet("color: #9ca3af;")
        self.lbl_selection = QLabel("选区: -"); self.lbl_selection.setStyleSheet("color: #9ca3af;")
        info_layout.addWidget(self.lbl_record_path); info_layout.addSpacing(20); info_layout.addWidget(self.lbl_selection); info_layout.addStretch()

        self.waveform = WaveformWidget(); self.waveform.selectionChanged.connect(self.update_selection_text)
        track_layout.addWidget(QLabel("<b>音轨</b>")); track_layout.addLayout(btn_layout); track_layout.addLayout(info_layout); track_layout.addWidget(self.waveform)
                # 👇👇👇 新增：引入双标签页结构 👇👇👇
        self.tabs = QTabWidget()
        # 替换为这段全新的美化样式：
        self.tabs.setStyleSheet("""
            QTabWidget::pane {
                border: none; /* 🔪 核心：彻底干掉自带的白色外边框 */
                background: transparent;
            }
            QTabBar::tab {
                background-color: #1f2937; /* 未选中时的暗色按钮背景 */
                color: #9ca3af;            /* 未选中时的灰色文字 */
                padding: 8px 25px;
                font-size: 13px;
                font-weight: bold;
                border-radius: 4px;        /* 圆角按钮设计 */
                margin-right: 8px;         /* 按钮之间的间距 */
                margin-bottom: 10px;       /* 按钮和下方界面的间距 */
            }
            QTabBar::tab:hover {
                background-color: #374151; /* 鼠标悬浮时的反馈 */
                color: #f3f4f6;
            }
            QTabBar::tab:selected {
                background-color: #0284c7; /* 选中时的填充主题蓝！ */
                color: #ffffff;
            }
        """)
        main_layout.addWidget(self.tabs, stretch=1)
        
        # === 标签一：精准识别与检索 ===
        tab_ident = QWidget()
        tab_ident_layout = QVBoxLayout(tab_ident)
        tab_ident_layout.setContentsMargins(0, 10, 0, 0)
        
        tab_ident_layout.addWidget(track_card) # 将音轨卡片放入 Tab1

        splitter = QSplitter(Qt.Orientation.Horizontal)
        results_card = QFrame(); results_card.setObjectName("card")
        res_layout = QVBoxLayout(results_card)
# --- 新增：带悬浮提示的表头布局 ---
        res_header_layout = QHBoxLayout()
        res_header_label = QLabel("<b>匹配结果（双击播放）</b>")
        
        # 👇 这里把 QLabel 换成我们自定义的 InstantToolTipLabel 👇
        info_icon = InstantToolTipLabel(" ℹ️ ")
        info_icon.setCursor(Qt.CursorShape.PointingHandCursor)
        
        # 兼容 Qt 的基础富文本格式
        tooltip_text = (
            "<p><b>【参数与评分含义说明】</b></p>"
            "<p><b>🎵 对齐哈希数 (Score)</b><br>"
            "表示录音与库中原曲在时间轴上<font color='#38bdf8'>完美重合的特征点数量</font>。<br>"
            "<font color='#10b981'>数值越大，匹配越精准！</font>（通常 >15 就是极其确定的匹配）</p>"
            
            "<p><b>⚙️ 最低哈希量 (门槛/及格线)</b><br>"
            "只有得分 ≥ 该值的音频才会显示在下方表格中。<br>"
            "• <b>框选短音效 (&lt;2秒) 时</b>：建议调低至 <font color='#fbbf24'>3 ~ 8</font>，防止漏掉真实结果。<br>"
            "• <b>框选长 BGM (&gt;5秒) 时</b>：建议调高至 <font color='#fbbf24'>15 ~ 30</font>，直接过滤杂音巧合。</p>"
            
            "<p><b>🏆 Top N</b><br>"
            "排行榜显示上限。最多只展示得分排名前 N 个匹配结果。</p>"
        )
        info_icon.setToolTip(tooltip_text)
        
        res_header_layout.addWidget(res_header_label)
        res_header_layout.addWidget(info_icon)
        res_header_layout.addStretch()
        # 👇👇👇 从这里开始新增代码：搜索框和搜索按钮 👇👇👇
        self.edit_search_npk = QLineEdit()
        self.edit_search_npk.setPlaceholderText("在结果中搜索 NPK...")
        self.edit_search_npk.setMinimumWidth(180)
        self.edit_search_npk.setClearButtonEnabled(True)  # 开启自带的清除(X)按钮
        
        self.btn_search_npk = QPushButton("搜索")
        self.btn_search_npk.setCursor(Qt.CursorShape.PointingHandCursor)
        
        # 绑定回车键和点击事件到过滤函数
        self.edit_search_npk.returnPressed.connect(self.filter_table_results)
        self.btn_search_npk.clicked.connect(self.filter_table_results)
        
        # 将搜索框和按钮添加到表头布局的最右侧
        res_header_layout.addWidget(self.edit_search_npk)
        res_header_layout.addWidget(self.btn_search_npk)
        # 👆👆👆 新增结束 👆👆👆
        res_layout.addLayout(res_header_layout)
        # ------------------------------------
        self.table = QTableWidget(0, 5)
        # Shazam 算法通过离散特征对齐数作为绝对评分！数字越大越对齐！
        self.table.setHorizontalHeaderLabels(["对齐哈希数(Score)", "时长(s)", "Size", "NPK", "OGG名"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(self.play_from_table)
        res_layout.addWidget(self.table)
        splitter.addWidget(results_card)

        search_card = QFrame(); search_card.setObjectName("card")
        search_card.setMaximumWidth(350)
        sch_layout = QVBoxLayout(search_card)
        sch_layout.addWidget(QLabel("<b>识别与目录设置</b>"))
        
        sch_layout.addWidget(QLabel("本地 NPK 资源目录:"))
        dir_layout = QHBoxLayout()
        self.edit_npk_dir = QLineEdit(self.settings.get("npk_dir", "")); self.edit_npk_dir.setPlaceholderText("例如: D:/Games/DNF/SoundPacks")
        btn_sel_dir = QPushButton("浏览"); btn_sel_dir.clicked.connect(self.select_npk_dir)
        dir_layout.addWidget(self.edit_npk_dir); dir_layout.addWidget(btn_sel_dir)
        sch_layout.addLayout(dir_layout)

        self.btn_import = QPushButton("导入索引")
        self.btn_import.clicked.connect(self.import_index)
        self.lbl_index = QLabel("未导入索引"); self.lbl_index.setStyleSheet("color: #9ca3af; font-size: 11px;")
        
        cfg_layout = QHBoxLayout()
        self.edit_topn = QLineEdit(str(self.settings.get("topn", 20)))
        self.edit_thresh = QLineEdit(str(self.settings.get("thresh", 15)))  # Shazam 模式默认最小对齐哈希点数
        cfg_layout.addWidget(QLabel("Top N:")); cfg_layout.addWidget(self.edit_topn)
        cfg_layout.addWidget(QLabel("最低哈希量:")); cfg_layout.addWidget(self.edit_thresh)
        
        self.btn_ident = QPushButton("识别（选区优先）"); self.btn_ident.setObjectName("primary"); self.btn_ident.setEnabled(False)
        self.btn_ident.clicked.connect(self.identify)
        
        self.lbl_status = QLabel("就绪"); self.lbl_status.setStyleSheet("color: #10b981;")
        sch_layout.addWidget(self.btn_import); sch_layout.addWidget(self.lbl_index); sch_layout.addLayout(cfg_layout)
        sch_layout.addWidget(self.btn_ident); sch_layout.addStretch(); sch_layout.addWidget(self.lbl_status)
        splitter.addWidget(search_card)

        # 👇👇👇 将 splitter 放入 Tab1，并设置右键菜单 👇👇👇
        tab_ident_layout.addWidget(splitter, stretch=1)
        self.tabs.addTab(tab_ident, "📍 识别与检索")
        
        # 开启表格一的右键菜单功能
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_table_menu)
        
        # === 标签二：自定义 NPK 制作舱 ===
        tab_replace = QWidget()
        self.init_replace_ui(tab_replace)
        self.tabs.addTab(tab_replace, "📍 音效 NPK 替换")
        # === 标签三：索引库训练 ===
        tab_trainer = QWidget()
        self.init_trainer_ui(tab_trainer)
        self.tabs.addTab(tab_trainer, "⚙️ 训练特征库")
        self.trainer_worker = None
        # 👆👆👆 替换结束 👆👆👆
        self.shortcut_space = QShortcut(QKeySequence(Qt.Key.Key_Space), self); self.shortcut_space.activated.connect(self.toggle_playback)
        self.play_timer = QTimer(self); self.play_timer.setInterval(30); self.play_timer.timeout.connect(self.update_playhead)
        self.play_start_time = self.play_duration = self.play_offset_time = 0
        QApplication.instance().installEventFilter(self)

    # ================= 训练特征库相关逻辑 =================
    def init_trainer_ui(self, parent_widget):
        layout = QVBoxLayout(parent_widget)
        layout.setContentsMargins(0, 10, 0, 0)

        path_card = QFrame(); path_card.setObjectName("card")
        path_layout = QGridLayout(path_card)
        
        self.trainer_edit_npk_dir = QLineEdit(self.settings.get("npk_dir", ""))
        self.trainer_edit_npk_dir.setPlaceholderText("选择包含 .npk 文件的目录 (支持子目录递归，增量更新)")
        btn_browse_npk = QPushButton("浏览..."); btn_browse_npk.clicked.connect(self.browse_npk_dir_for_trainer)

        last_db = self.settings.get("last_index_path", "dnf_music_index.sqlite")
        self.trainer_edit_out_index = QLineEdit(last_db)
        btn_browse_db = QPushButton("浏览..."); btn_browse_db.clicked.connect(self.browse_db_path_for_trainer)

        path_layout.addWidget(QLabel("NPK 资源目录:"), 0, 0)
        path_layout.addWidget(self.trainer_edit_npk_dir, 0, 1)
        path_layout.addWidget(btn_browse_npk, 0, 2)
        path_layout.addWidget(QLabel("输出特征数据库:"), 1, 0)
        path_layout.addWidget(self.trainer_edit_out_index, 1, 1)
        path_layout.addWidget(btn_browse_db, 1, 2)
        layout.addWidget(path_card)

        cfg_card = QFrame(); cfg_card.setObjectName("card")
        cfg_layout = QGridLayout(cfg_card)
        self.trainer_edit_workers = QLineEdit(str(self.settings.get("trainer_workers", 2)))
        cfg_layout.addWidget(QLabel("并发进程数(CPU核数):"), 0, 0)
        cfg_layout.addWidget(self.trainer_edit_workers, 0, 1)
        layout.addWidget(cfg_card)

        action_layout = QHBoxLayout()
        self.trainer_btn_start = QPushButton("🚀 开始增量训练")
        self.trainer_btn_start.setObjectName("primary")
        self.trainer_btn_start.clicked.connect(self.start_training)
        
        self.trainer_btn_stop = QPushButton("🛑 中止训练")
        self.trainer_btn_stop.setEnabled(False)
        self.trainer_btn_stop.clicked.connect(self.stop_training)
        
        self.trainer_progress_bar = QProgressBar()
        self.trainer_progress_bar.setValue(0)
        
        action_layout.addWidget(self.trainer_btn_start)
        action_layout.addWidget(self.trainer_btn_stop)
        action_layout.addWidget(self.trainer_progress_bar, stretch=1)
        layout.addLayout(action_layout)

        self.trainer_console = QTextEdit()
        self.trainer_console.setReadOnly(True)
        self.trainer_console.setStyleSheet("background-color: #12181f; border: 1px solid #374151; font-family: 'Consolas'; font-size: 12px;")
        layout.addWidget(self.trainer_console, stretch=1)

    def browse_npk_dir_for_trainer(self):
        path = QFileDialog.getExistingDirectory(self, "选择包含 NPK 文件的目录")
        if path:
            self.trainer_edit_npk_dir.setText(path)
            self.settings.set("npk_dir", path)

    def browse_db_path_for_trainer(self):
        path, _ = QFileDialog.getSaveFileName(self, "选择/创建特征索引文件", "dnf_music_index.sqlite", "SQLite DB (*.sqlite *.db)")
        if path:
            self.trainer_edit_out_index.setText(path)

    def log_trainer_msg(self, msg: str):
        self.trainer_console.append(msg)
        self.trainer_console.moveCursor(QTextCursor.MoveOperation.End)

    def update_trainer_progress(self, current: int, total: int):
        self.trainer_progress_bar.setMaximum(total)
        self.trainer_progress_bar.setValue(current)

    def start_training(self):
        if not self.trainer_edit_npk_dir.text() or not self.trainer_edit_out_index.text():
            QMessageBox.warning(self, "警告", "请填写完整的路径！")
            return
            
        self.trainer_console.clear()
        self.trainer_btn_start.setEnabled(False)
        self.trainer_btn_stop.setEnabled(True)
        
        try: workers = int(self.trainer_edit_workers.text().strip() or "1")
        except Exception: workers = 1
        workers = max(1, workers)
        self.settings.set("trainer_workers", workers)

        cfg = TrainerConfig(
            ffmpeg_path=self.ffmpeg_path,
            npk_dir=self.trainer_edit_npk_dir.text().strip(),
            out_index=self.trainer_edit_out_index.text().strip(),
            workers=workers
        )
        self.trainer_worker = TrainerWorker(cfg)
        self.trainer_worker.log_sig.connect(self.log_trainer_msg)
        self.trainer_worker.progress_sig.connect(self.update_trainer_progress)
        self.trainer_worker.finished_sig.connect(self.on_training_finished)
        self.trainer_worker.error_sig.connect(self.on_training_error)
        self.trainer_worker.start()

    def stop_training(self):
        if getattr(self, "trainer_worker", None):
            self.trainer_btn_stop.setEnabled(False)
            self.log_trainer_msg("\n[ 系统 ] 已发送停止请求，等待当前特征提取结束并安全中止...")
            self.trainer_worker.requestInterruption()

    def on_training_finished(self, ins, upd, dele):
        self.log_trainer_msg(f"\n✅ 训练与索引更新结束！ 新增 {ins} | 更新 {upd} | 删除失效 {dele}")
        self.trainer_btn_start.setEnabled(True)
        self.trainer_btn_stop.setEnabled(False)
        # 顺便将最新的 DB 路径传给主页索引设置
        last_db = self.trainer_edit_out_index.text().strip()
        self.settings.set("last_index_path", last_db)

    def on_training_error(self, err_msg):
        self.log_trainer_msg(f"\n❌ 发生错误:\n{err_msg}")
        self.trainer_btn_start.setEnabled(True)
        self.trainer_btn_stop.setEnabled(False)
        
    # ================= 制作舱切片工作流 (重点重构) =================
    def init_replace_ui(self, parent_widget):
        layout = QVBoxLayout(parent_widget)
        layout.setContentsMargins(0, 10, 0, 0)
        
        splitter = QSplitter(Qt.Orientation.Vertical)
        
        # === ⬆️ 上半部分：音视频切片工作台 ===
        top_card = QFrame(); top_card.setObjectName("card")
        top_layout = QVBoxLayout(top_card)
        
        toolbar = QHBoxLayout()
        self.btn_rep_import = QPushButton("📁 导入长音频/视频进行切片")
        self.btn_rep_import.setObjectName("primary")
        self.btn_rep_play_sel = QPushButton("▶️ 播放当前选区")
        self.btn_rep_play_stop = QPushButton("⏹️ 停止")
        self.btn_rep_play_sel.setEnabled(False)
        self.btn_rep_play_stop.setEnabled(False)
        
        self.lbl_rep_status = QLabel("就绪，支持剥离 MP4视频音轨)")
        self.lbl_rep_status.setStyleSheet("color: #9ca3af;")
        self.lbl_rep_selection = QLabel("选段: -")
        self.lbl_rep_selection.setStyleSheet("color: #38bdf8; font-weight: bold;")
        
        toolbar.addWidget(self.btn_rep_import)
        toolbar.addSpacing(15)
        toolbar.addWidget(self.btn_rep_play_sel)
        toolbar.addWidget(self.btn_rep_play_stop)
        toolbar.addSpacing(20)
        toolbar.addWidget(self.lbl_rep_status)
        toolbar.addStretch()
        toolbar.addWidget(self.lbl_rep_selection)
        
        self.rep_waveform = WaveformWidget()
        self.rep_waveform.setMinimumHeight(150)
        self.rep_waveform.selectionChanged.connect(self.update_rep_selection_text)
        
        self.btn_rep_import.clicked.connect(self.rep_import_media)
        self.btn_rep_play_sel.clicked.connect(self.rep_play_selection)
        self.btn_rep_play_stop.clicked.connect(self.stop_play)
        
        top_layout.addWidget(QLabel("<b>✂️ 切片工作台</b>（在波形中框选后，点击下方表格的 [✂️ 选区] 即可填入！）"))
        top_layout.addLayout(toolbar)
        top_layout.addWidget(self.rep_waveform)
        
        # === ⬇️ 下半部分：替换映射表 ===
        bottom_card = QFrame(); bottom_card.setObjectName("card")
        bottom_layout = QVBoxLayout(bottom_card)
        
        # 👇👇👇 核心修改 1：新增带按钮的表头布局 👇👇👇
        rep_header_layout = QHBoxLayout()
        lbl_info = QLabel("<b>📝 替换映射表</b>（在【识别】页面右键添加，或导入外部 NPK 二次修改）")
        self.btn_import_ext_npk = QPushButton("📥 导入 NPK ")
        self.btn_import_ext_npk.setObjectName("primary")
        self.btn_import_ext_npk.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import_ext_npk.clicked.connect(self.import_external_npk)
        
        rep_header_layout.addWidget(lbl_info)
        rep_header_layout.addStretch()
        rep_header_layout.addWidget(self.btn_import_ext_npk)
        bottom_layout.addLayout(rep_header_layout)
        # 👆👆👆 核心修改 1 结束 👆👆👆
        
        self.rep_table = QTableWidget(0, 4)
        self.rep_table.setHorizontalHeaderLabels(["原游戏音频 (目标路径)", "状态", "你的自定义音频 (内存切片/本地文件)", "操作"])
        self.rep_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.rep_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.rep_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.rep_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.rep_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.rep_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.rep_table.setAlternatingRowColors(True)
        self.rep_table.cellDoubleClicked.connect(self.play_from_rep_table)
        bottom_layout.addWidget(self.rep_table, stretch=1)
        
        footer_layout = QHBoxLayout()
        self.lbl_rep_stats = QLabel("待打包音频数：0 个 / 已就绪：0 个")
        self.lbl_rep_stats.setStyleSheet("font-weight: bold; color: #9ca3af; font-size: 13px;")
        
        self.btn_generate_npk = QPushButton("📦 一键生成自定义 NPK 补丁")
        self.btn_generate_npk.setObjectName("primary")
        self.btn_generate_npk.setMinimumHeight(40)
        self.btn_generate_npk.setEnabled(False)
        self.btn_generate_npk.clicked.connect(self.generate_custom_npk)
        
        footer_layout.addWidget(self.lbl_rep_stats)
        footer_layout.addStretch()
        footer_layout.addWidget(self.btn_generate_npk)
        bottom_layout.addLayout(footer_layout)
        
        splitter.addWidget(top_card)
        splitter.addWidget(bottom_card)
        splitter.setSizes([300, 450]) 
        
        layout.addWidget(splitter)

    def import_external_npk(self):
        """物理无损解压外部 NPK，并智能填入替换表"""
        if NPK is None:
            QMessageBox.warning(self, "错误", "缺少库，无法读取 NPK。")
            return
            
        path, _ = QFileDialog.getOpenFileName(self, "选择要二次修改的 NPK", "", "NPK Files (*.npk)")
        if not path: return
        
        temp_dir = os.path.abspath("./temp_extracted_npk")
        os.makedirs(temp_dir, exist_ok=True)
        
        self.lbl_rep_status.setText("📦 正在无损提取 NPK 数据，请稍候...")
        QApplication.processEvents()
        
        try:
            with open(path, "rb") as f:
                npk = NPK.open(f)
                npk.load_all()
                
            added = 0
            npk_basename = os.path.basename(path)
            
            for x in npk.files:
                internal_path = str(x.name)
                
                # 1. 物理提取 OGG 到隐藏的临时文件夹
                safe_name = internal_path.replace("/", "_").replace("\\", "_")
                out_ogg = os.path.join(temp_dir, f"{int(time.time()*1000)}_{safe_name}")
                with open(out_ogg, "wb") as out_f:
                    out_f.write(x.data)
                    
                # 2. 智能猜测原版官方 NPK 的名字 (例: sounds/char/sword.ogg -> sounds_char.npk)
                parts = internal_path.replace("\\", "/").split("/")
                guessed_npk = "_".join(parts[:-1]) + ".npk" if len(parts) > 1 else "sounds.npk"
                    
                # 查重防重复导入
                duplicate = False
                for i in range(self.rep_table.rowCount()):
                    if self.rep_table.item(i, 0).text() == internal_path:
                        duplicate = True; break
                if duplicate: continue
                
                # 3. 填入表格
                row = self.rep_table.rowCount()
                self.rep_table.insertRow(row)
                
                # 第 0 列：绑定猜测的原 NPK 名
                item_ogg = QTableWidgetItem(internal_path)
                item_ogg.setData(Qt.ItemDataRole.UserRole, guessed_npk)
                item_ogg.setToolTip(f"🎵 双击试听：官方原版音频\n(系统智能猜测其位于: {guessed_npk})")
                self.rep_table.setItem(row, 0, item_ogg)
                
                lbl_arrow = QLabel(" ➡️ "); lbl_arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.rep_table.setCellWidget(row, 1, lbl_arrow)
                
                # 第 2 列：绑定刚才提取出来的物理 OGG 文件！
                item_local = QTableWidgetItem(f"[📦 提取自: {npk_basename}]")
                item_local.setForeground(QColor("#38bdf8"))
                item_local.setData(Qt.ItemDataRole.UserRole, out_ogg)
                item_local.setToolTip("🎵 双击试听：外部 NPK 中提取的音频 (可再次替换)")
                self.rep_table.setItem(row, 2, item_local)
                
                # 第 3 列：操作按钮
                w_opts = QWidget(); l_opts = QHBoxLayout(w_opts)
                l_opts.setContentsMargins(2, 2, 2, 2); l_opts.setSpacing(6)
                
                btn_slice = QPushButton("✂️ 选区"); btn_slice.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_browse = QPushButton("📁 本地"); btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_remove = QPushButton("❌ 移除"); btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
                
                btn_slice.clicked.connect(lambda _, n=internal_path: self.fill_slice_replacement(n))
                btn_browse.clicked.connect(lambda _, n=internal_path: self.browse_replacement(n))
                btn_remove.clicked.connect(lambda _, n=internal_path: self.remove_replacement(n))
                
                l_opts.addWidget(btn_slice); l_opts.addWidget(btn_browse); l_opts.addWidget(btn_remove)
                self.rep_table.setCellWidget(row, 3, w_opts)
                
                added += 1
            
            self.update_rep_stats()
            self.show_msg(f"✅ 成功从外部 NPK 提取了 {added} 个音频并填入列表！")
            self.lbl_rep_status.setText("提取完毕，您可以直接双击列表试听提取的声音，或进行二次替换。")
            
        except Exception as e:
            QMessageBox.critical(self, "错误", f"读取外部 NPK 失败：\n{e}")
            self.lbl_rep_status.setText("提取失败。")
            
    def rep_import_media(self):
        self.stop_play()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择用于切片的媒体文件", "", 
            "Media Files (*.mp3 *.wav *.ogg *.flac *.m4a *.mp4 *.flv *.mkv);;All Files (*)"
        )
        if not path: return
        
        self.rep_current_media_path = path
        self.lbl_rep_status.setText(f"解析中: {os.path.basename(path)}...")
        self.btn_rep_import.setEnabled(False)
        
        self.rep_dec_worker = DecodeAudioWorker(path, self.ffmpeg_path)
        self.rep_dec_worker.finished.connect(self.on_rep_audio_loaded)
        self.rep_dec_worker.error.connect(self.on_rep_audio_error)
        self.rep_dec_worker.start()

    def on_rep_audio_loaded(self, samples, sr):
        self.rep_waveform.set_audio(samples, sr)
        self.lbl_rep_status.setText(f"加载成功: 时长 {self.rep_waveform.duration:.2f}s")
        self.btn_rep_import.setEnabled(True)
        self.btn_rep_play_sel.setEnabled(True)

    def on_rep_audio_error(self, e):
        self.lbl_rep_status.setText(f"加载失败: {e}")
        self.btn_rep_import.setEnabled(True)

    def update_rep_selection_text(self):
        sel = self.rep_waveform.get_selection_seconds()
        self.lbl_rep_selection.setText(f"选段: {sel[0]:.3f}s ~ {sel[1]:.3f}s" if sel else "选段: -")

    def rep_play_selection(self):
        if not self.rep_current_media_path: return
        sel = self.rep_waveform.get_selection_seconds()
        if sel: 
            self._exec_play(self.rep_current_media_path, sel[0], sel[1] - sel[0], target_waveform=self.rep_waveform)
        else: 
            self._exec_play(self.rep_current_media_path, 0, self.rep_waveform.duration, target_waveform=self.rep_waveform)

    # ================= 播放器引擎分流控制 =================
# ================= 播放器引擎分流控制 (PyAudio 毫秒级同步版) =================
    
    def update_playhead(self):
        # 动画由实际的音频输出帧数驱动，绝对不卡顿
        if not self.play_stream or not self.play_stream.is_active():
            self.stop_play()
            return
            
        # 💡 核心修复：内部播放器每次只喂被切片后的数据，所以 current_frame 是从 0 起步的相对帧。
        # 相对帧数 / 采样率 = 这段选区已经播了多久 (秒)
        elapsed_seconds = self.play_current_frame / self.play_sr
        
        # 自动将播放头数据喂给当前正在活跃的波形面板
        if self.active_waveform and self.active_waveform.duration > 0:
            # 波形上的绝对红线位置 = 起点秒数 + 播放了的秒数
            self.active_waveform.playhead_time = self.play_offset_time + elapsed_seconds
            self.active_waveform.update()

    def play_all(self):
        if not self.current_wav_path: return
        self._exec_play(self.current_wav_path, 0, self.waveform.duration, target_waveform=self.waveform)

    def play_selection(self):
        if not self.current_wav_path: return
        sel = self.waveform.get_selection_seconds()
        if sel: self._exec_play(self.current_wav_path, sel[0], sel[1] - sel[0], target_waveform=self.waveform)
        else: self.play_all()

    def _exec_play(self, path, ss, t, target_waveform=None):
        self.stop_play()
        self.active_waveform = target_waveform

        if pyaudio_pwp is None:
            self.show_msg("错误：缺少库，无法播放")
            return

        # 1. 引擎“心跳检测”与复活机制
        if self.pa_instance:
            try: self.pa_instance.get_device_count()
            except Exception: self.pa_instance = None
            
        if not self.pa_instance:
            try: self.pa_instance = pyaudio_pwp.PyAudio()
            except Exception as e:
                self.show_msg(f"声卡引擎初始化失败: {e}")
                return

        try:
            # 2. 智能抓取当前系统“最原生”的主力输出设备 (WASAPI / DirectSound)
            out_dev_info = None
            try:
                # 优先尝试获取 WASAPI 的默认输出
                wasapi_info = self.pa_instance.get_host_api_info_by_type(pyaudio_pwp.paWASAPI)
                out_dev_idx = wasapi_info["defaultOutputDevice"]
                out_dev_info = self.pa_instance.get_device_info_by_index(out_dev_idx)
            except Exception:
                # 兜底：获取全局默认输出
                out_dev_info = self.pa_instance.get_default_output_device_info()
                out_dev_idx = out_dev_info["index"]

            if not out_dev_info:
                raise RuntimeError("找不到任何有效的扬声器/输出设备！")

            # 💡 核心修复 A：读取声卡硬件“最舒服”的母带采样率 (通常是 44100 或 48000)
            hardware_sr = int(out_dev_info["defaultSampleRate"])

            # 3. 读取或复用内存音频数据 (这里的原始数据为了 Shazam 算法，固定是 22050Hz)
            if target_waveform and target_waveform.has_audio():
                raw_audio_data = target_waveform.samples
                raw_sr = target_waveform.sample_rate
            else:
                if not os.path.exists(path): return
                raw_audio_data, raw_sr = _decode_wav(path)

            # 4. 精确截取需要的试听片段 (基于 22050Hz)
            start_frame = int(ss * raw_sr)
            end_frame = int((ss + t) * raw_sr) if t < 9999 else len(raw_audio_data)
            end_frame = max(start_frame + 1, min(end_frame, len(raw_audio_data)))
            
            slice_audio = raw_audio_data[start_frame:end_frame]

            # 💡 核心修复 B：如果声卡挑食，我们在内存里用极高精度的 scipy 算法瞬间完成重采样！
            if raw_sr != hardware_sr:
                # 计算目标重采样的总帧数
                target_frames = int(round(len(slice_audio) * float(hardware_sr) / raw_sr))
                # 高质量重采样
                play_audio = signal.resample(slice_audio, target_frames)
            else:
                play_audio = slice_audio

            # 💡 核心修复 C：绝对防爆音限幅器 (Clipping Limiter)
            # 强制把所有溢出的浮点数削平在 [-1.0, 1.0] 之间，彻底消灭乘法溢出导致的“刺耳相位反转撕裂声”
            play_audio = np.clip(play_audio, -1.0, 1.0)

            # 5. 配置播放器状态机
            self.play_audio_data = play_audio
            self.play_current_frame = 0
            self.play_end_frame = len(play_audio)
            
            # 这里记录动画需要的时间参数，注意动画仍然以秒为单位推进，所以重采样不影响红线速度
            self.play_sr = hardware_sr 
            self.play_offset_time = ss

            # 6. 回调函数：推送 16-bit 格式音频至原生声卡通道
            def callback(in_data, frame_count, time_info, status):
                if self.play_current_frame >= self.play_end_frame:
                    return (np.zeros(frame_count, dtype=np.int16).tobytes(), pyaudio_pwp.paComplete)
                    
                frames_left = self.play_end_frame - self.play_current_frame
                chunk_size = min(frame_count, frames_left)
                
                chunk = self.play_audio_data[self.play_current_frame : self.play_current_frame + chunk_size]
                self.play_current_frame += chunk_size
                
                # 如果是最后一帧不足以填满声卡的缓冲区，用静音(0)补齐，防止尾音破音
                if chunk_size < frame_count:
                    chunk = np.pad(chunk, (0, frame_count - chunk_size), 'constant')
                    
                # 安全地放大到 16-bit 整数，因为前面已经 Clip 限幅过了，这里绝对不会溢出报错！
                chunk_int16 = (chunk * 32767.0).astype(np.int16)
                return (chunk_int16.tobytes(), pyaudio_pwp.paContinue)

            # 7. 开启最高兼容性的输出流
            self.play_stream = self.pa_instance.open(
                format=pyaudio_pwp.paInt16,       
                channels=1,
                rate=hardware_sr,                 # 投其所好，喂给声卡它最想要的母带采样率
                output=True,
                output_device_index=out_dev_idx,  # 走系统最原生的通道
                stream_callback=callback
            )
            self.play_stream.start_stream()
            
            # UI 按钮状态互斥
            if target_waveform == self.waveform:
                self.btn_play_all.setEnabled(False)
                self.btn_play_sel.setEnabled(False)
                self.btn_play_stop.setEnabled(True)
            elif target_waveform == getattr(self, 'rep_waveform', None):
                self.btn_rep_play_sel.setEnabled(False)
                self.btn_rep_play_stop.setEnabled(True)
                
            self.play_timer.start()
        except Exception as e:
            self.show_msg(f"高保真内存播放失败: {e}")

    def stop_play(self):
        self.play_timer.stop()
        
        # 停止并释放 PyAudio 内存流
        if self.play_stream:
            try:
                self.play_stream.stop_stream()
                self.play_stream.close()
            except: pass
            self.play_stream = None
            
        self.play_audio_data = None
            
        # 暴力清空所有的播放头痕迹
        if hasattr(self, 'waveform'):
            self.waveform.playhead_time = None
            self.waveform.update()
            self.btn_play_all.setEnabled(self.waveform.has_audio())
            self.btn_play_sel.setEnabled(self.waveform.has_audio())
            self.btn_play_stop.setEnabled(False)
            
        if hasattr(self, 'rep_waveform'):
            self.rep_waveform.playhead_time = None
            self.rep_waveform.update()
            if hasattr(self, 'btn_rep_play_sel'):
                self.btn_rep_play_sel.setEnabled(self.rep_waveform.has_audio())
                self.btn_rep_play_stop.setEnabled(False)

    
        
    def toggle_playback(self):
        if isinstance(self.focusWidget(), QLineEdit): self.focusWidget().insert(" "); return
        if self.play_proc is not None: self.stop_play()
        else:
            # 根据当前所在的 Tab 页智能判断播放哪个波形
            if self.tabs.currentIndex() == 0 and self.current_wav_path:
                self.play_selection()
            elif self.tabs.currentIndex() == 1 and hasattr(self, 'rep_current_media_path') and self.rep_current_media_path:
                self.rep_play_selection()
                
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.MouseButtonPress:
            focused_widget = QApplication.focusWidget()
            if isinstance(focused_widget, QLineEdit):
                if obj is not focused_widget:
                    focused_widget.clearFocus()
        return super().eventFilter(obj, event)

    # ================= 原有框架与替换表逻辑更新 =================
    def init_workers(self):
        self.dnf_thread = DnfMonitorThread()
        self.dnf_thread.status_updated.connect(self.update_dnf_status)
        self.dnf_thread.start()

    def show_msg(self, text): self.statusBar().showMessage(text, 5000)

    def scan_devices(self):
        self.lbl_status.setText("扫描设备中...")
        loopback = list_pyaudio_loopback_devices()
        default_out = get_default_output_device_name()
        
        self.cb_devices.blockSignals(True); self.cb_devices.clear()
        target_idx = 0
        for i, dev in enumerate(loopback):
            name = dev["name"]
            if default_out and default_out in name: name = f"[Default] {name}"; target_idx = i
            self.cb_devices.addItem(name, userData=f"pyaudio:{dev['index']}")
        
        if loopback: self.cb_devices.setCurrentIndex(target_idx); self.on_device_changed(target_idx)
        else: self.show_msg("未找到 loopback 设备")
        self.cb_devices.blockSignals(False); self.lbl_status.setText("就绪")

    def on_device_changed(self, idx):
        if idx < 0: return
        data = self.cb_devices.itemData(idx)
        if data:
            self.record_device = data; self.record_backend = "pyaudio"
            self.settings.set("audio_device", data)

    def update_dnf_status(self, found, label, pids):
        self.game_pids = pids
        if found: self.dnf_lbl.setText(f"游戏: {label}"); self.dnf_lbl.setStyleSheet("color: #2ecc71; font-weight: bold;")
        else: self.dnf_lbl.setText("游戏: 未检测到"); self.dnf_lbl.setStyleSheet("color: #e74c3c; font-weight: bold;")

    def update_selection_text(self):
        sel = self.waveform.get_selection_seconds()
        self.lbl_selection.setText(f"选区: {sel[0]:.3f}s ~ {sel[1]:.3f}s" if sel else "选区: -")

    def get_recording_path(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if self.chk_save.isChecked(): os.makedirs("recordings", exist_ok=True); return os.path.abspath(f"recordings/{ts}.wav")
        return os.path.join(tempfile.gettempdir(), f"dnf_rec_{ts}.wav")

    def start_recording(self):
        if self.pa_recording or self.record_proc: return
        if self.game_pids: bring_window_to_front_by_pids(self.game_pids)
        if not self.record_device: self.show_msg("请先选择录音设备"); return

        out_wav = self.get_recording_path()
        if self.record_backend == "pyaudio" and pyaudio_pwp:
            try:
                dev_idx = int(self.record_device.split(":")[1])
                self.pa_instance = pyaudio_pwp.PyAudio()
                dev_info = self.pa_instance.get_device_info_by_index(dev_idx)
                rate = int(dev_info["defaultSampleRate"])
                
                self.pa_stream = self.pa_instance.open(
                    format=pyaudio_pwp.paInt16, channels=2, rate=rate,
                    input=True, input_device_index=dev_idx, frames_per_buffer=1024, start=False
                )
                self.pa_frames = []; self.pa_recording = True; self.current_wav_path = out_wav
                self.pa_stream.start_stream()
                
                def rec_thread():
                    while self.pa_recording:
                        try:
                            data = self.pa_stream.read(1024, exception_on_overflow=False)
                            if data: self.pa_frames.append(data)
                        except: break
                        
                self._record_thread = threading.Thread(target=rec_thread, daemon=True)
                self._record_thread.start()
            except Exception as e: self.show_msg(f"录音失败: {e}"); return
        else: self.show_msg("暂不支持"); return

        self.lbl_record_path.setText(f"录音: {os.path.basename(out_wav)}")
        self.lbl_status.setText("录制中...")
        self.btn_rec_start.setEnabled(False); self.btn_rec_stop.setEnabled(True)

    def stop_recording(self):
        if self.pa_recording:
            self.pa_recording = False
            if self._record_thread: self._record_thread.join(timeout=1.0)
            if self.pa_stream:
                try: self.pa_stream.stop_stream(); self.pa_stream.close()
                except: pass
            if self.pa_frames and self.current_wav_path:
                try:
                    with wave.open(self.current_wav_path, "wb") as wf:
                        wf.setnchannels(2); wf.setsampwidth(self.pa_instance.get_sample_size(pyaudio_pwp.paInt16))
                        wf.setframerate(int(self.pa_instance.get_device_info_by_index(int(self.record_device.split(":")[1]))["defaultSampleRate"]))
                        wf.writeframes(b"".join(self.pa_frames))
                    self.pa_frames = []
                except Exception as e: self.lbl_status.setText(f"保存失败: {e}")
            if self.pa_instance: self.pa_instance.terminate()

        self.btn_rec_start.setEnabled(True); self.btn_rec_stop.setEnabled(False); self.lbl_status.setText("解析录音...")
        
        if self.current_wav_path and os.path.exists(self.current_wav_path):
            self.dec_worker = DecodeAudioWorker(self.current_wav_path, self.ffmpeg_path)
            self.dec_worker.finished.connect(self.on_audio_loaded)
            self.dec_worker.error.connect(self.on_audio_load_error)
            self.dec_worker.start()

    def import_audio_file(self):
        if self.pa_recording or self.record_proc:
            self.show_msg("录音中，无法导入文件")
            return
            
        path, _ = QFileDialog.getOpenFileName(
            self, "选择音频文件", "", 
            "Audio Files (*.mp3 *.wav *.ogg *.flac *.m4a);;All Files (*)"
        )
        if not path: return
        
        self.stop_play()
        self.current_wav_path = path  # 复用当前音频路径变量
        self.lbl_record_path.setText(f"音频: {os.path.basename(path)}")
        self.lbl_status.setText("解析音频中...")
        
        self.btn_rec_start.setEnabled(False)
        self.btn_import_audio.setEnabled(False)
        
        self.dec_worker = DecodeAudioWorker(path, self.ffmpeg_path)
        self.dec_worker.finished.connect(self.on_audio_loaded)
        self.dec_worker.error.connect(self.on_audio_load_error)
        self.dec_worker.start()

    def on_audio_loaded(self, samples, sr):
        self.waveform.set_audio(samples, sr)
        self.lbl_status.setText(f"音频加载完成: {self.waveform.duration:.2f}s")
        self.btn_rec_start.setEnabled(True)
        self.btn_import_audio.setEnabled(True)
        self.btn_play_all.setEnabled(True)
        self.btn_play_sel.setEnabled(True)
        self.update_ident_btn()

    def on_audio_load_error(self, e):
        self.lbl_status.setText(f"加载失败: {e}")
        self.btn_rec_start.setEnabled(True)
        self.btn_import_audio.setEnabled(True)

    def update_ident_btn(self):
        self.btn_ident.setEnabled(self.waveform.has_audio() and bool(self.index_meta))
    
    def filter_table_results(self):
        # 获取搜索词，去除首尾空格，并统一转为小写（忽略大小写）
        keyword = self.edit_search_npk.text().strip().lower()
        
        row_count = self.table.rowCount()
        for row in range(row_count):
            # 获取第 4 列（索引 3）的内容：NPK 列
            item = self.table.item(row, 3)
            if item:
                npk_name = item.text().lower()
                # 如果搜索词为空，或者搜索词在 NPK 名字中，则显示该行；否则隐藏
                if not keyword or keyword in npk_name:
                    self.table.setRowHidden(row, False)
                else:
                    self.table.setRowHidden(row, True)
                    
    def import_index(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择索引文件", "", "SQLite (*.sqlite *.sqlite3 *.db);;All Files (*)")
        if not path: return
        
        self.lbl_status.setText("加载索引...")
        self.btn_import.setEnabled(False)
        self.idx_worker = LoadIndexWorker(path)
        self.idx_worker.finished.connect(self.on_index_loaded)
        self.idx_worker.error.connect(lambda e: self.show_msg(f"导入失败: {e}"))
        self.idx_worker.start()

    def on_index_loaded(self, path, meta):
        self.index_path, self.index_meta = path, meta
        self.lbl_index.setText(f"已导入: {os.path.basename(path)} ({len(meta)}首歌曲)")
        self.lbl_status.setText("索引已就绪")
        self.btn_import.setEnabled(True)
        self.update_ident_btn()
        self.settings.set("last_index_path", os.path.abspath(path))

    def identify(self):
        if not self.waveform.has_audio() or not self.index_meta: return
        try:
            topn = int(self.edit_topn.text())
            thresh = int(self.edit_thresh.text())
            self.settings.set("topn", topn); self.settings.set("thresh", thresh)
        except ValueError: self.show_msg("参数格式错误"); return

        sel_samples = self.waveform.get_selection_samples()
        if sel_samples is None: sel_samples = self.waveform.samples

        self.btn_ident.setEnabled(False)
        self.lbl_status.setText("识别中...")
        
        self.id_worker = IdentifyWorker(sel_samples, self.waveform.sample_rate, self.index_path, self.index_meta, topn, thresh)
        self.id_worker.finished.connect(self.on_identify_finished)
        self.id_worker.error.connect(lambda e: self.lbl_status.setText(f"识别出错: {e}"))
        self.id_worker.start()

    def on_identify_finished(self, results):
        self.btn_ident.setEnabled(True)
        self.edit_search_npk.clear()
        self.table.setRowCount(0)
        for i, r in enumerate(results):
            self.table.insertRow(i)
            # score 是匹配成功的对齐点数量
            self.table.setItem(i, 0, QTableWidgetItem(str(r.score)))
            self.table.setItem(i, 1, QTableWidgetItem(f"{r.duration:.2f}"))
            self.table.setItem(i, 2, QTableWidgetItem(str(r.ogg_size)))
            self.table.setItem(i, 3, QTableWidgetItem(os.path.basename(r.npk_path)))
            self.table.setItem(i, 4, QTableWidgetItem(r.ogg_name))
            self.table.item(i, 3).setData(Qt.ItemDataRole.UserRole, r.npk_path)
            
        self.lbl_status.setText(f"识别完成: 找到 {len(results)} 条极可能匹配")

    def select_npk_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择 NPK 文件所在的目录")
        if path: self.edit_npk_dir.setText(path); self.settings.set("npk_dir", path)

    def play_from_rep_table(self, row, col):
        """替换页表格面的双击播放逻辑"""
        # 如果双击的是第 0 列（原游戏音频）
        if col == 0:
            if NPK is None:
                QMessageBox.warning(self, "错误", "缺少库，无法读取 NPK。"); return
            
            rel_path = self.rep_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            ogg_name = self.rep_table.item(row, 0).text()
            base_dir = self.edit_npk_dir.text().strip()
            # 👇👇👇 核心拦截 1：目录未设置报警
            if not base_dir: 
                QMessageBox.warning(self, "⚠️ 需要设置 NPK 目录", 
                    "您必须先在右侧【识别】页面设置 DNF 的 SoundPacks 文件夹路径，\n"
                    "系统才能去游戏包里找官方原版音频给您试听！")
                return
                
            npk_path = os.path.join(base_dir, rel_path)
            
            # 👇👇👇 核心拦截 2：原文件找不到报警 (针对外部导入的包)
            if not os.path.exists(npk_path): 
                QMessageBox.warning(self, "❌ 找不到官方原版文件", 
                    f"系统在您的游戏目录中找不到对应的原版 NPK 文件：\n"
                    f"{npk_path}\n\n"
                    f"可能原因：\n"
                    f"1. 该音频是作者自己强行新增的，官方根本没有这个文件。\n"
                    f"2. 您的本地游戏目录设置有误。")
                return
            
            # 复用原有的 NPK 音频提取和播放缓存逻辑
            cache_key = (npk_path, ogg_name)
            if cache_key in self._wav_cache and os.path.exists(self._wav_cache[cache_key]):
                self._exec_play(self._wav_cache[cache_key], 0, 9999); return

            try:
                if npk_path not in self._npk_cache:
                    with open(npk_path, "rb") as f:
                        npk = NPK.open(f); npk.load_all()
                    self._npk_cache[npk_path] = npk
                
                ogg_bytes = None
                for x in self._npk_cache[npk_path].files:
                    if str(x.name) == ogg_name: ogg_bytes = bytes(x.data); break
                        
                if not ogg_bytes: raise FileNotFoundError("未找到该音频")
                
                out_wav = os.path.join(tempfile.gettempdir(), f"npk_{hash(cache_key)}.wav")
                _decode_ogg_to_wav(self.ffmpeg_path, ogg_bytes, out_wav)
                self._wav_cache[cache_key] = out_wav
                self._exec_play(out_wav, 0, 9999)
            except Exception as e: self.show_msg(f"提取播放失败: {e}")

        # 如果双击的是第 2 列（自定义本地音频）
        elif col == 2:
            # 优先读取背地里绑定的真实切片路径或本地路径
            real_path = self.rep_table.item(row, 2).data(Qt.ItemDataRole.UserRole)
            if not real_path:
                real_path = self.rep_table.item(row, 2).text()
                
            if real_path and real_path != "[请选择替换文件...]" and os.path.exists(real_path):
                self._exec_play(real_path, 0, 9999)
            else:
                self.show_msg("请先点击右侧的 [✂️ 选区] 或 [📁 本地] 为其指定自定义音频后再试听")
                
    def play_from_table(self, row, col):
        if NPK is None:
            QMessageBox.warning(self, "错误", "缺少库，无法读取 NPK。"); return
            
        rel_path = self.table.item(row, 3).data(Qt.ItemDataRole.UserRole)
        ogg_name = self.table.item(row, 4).text()
        base_dir = self.edit_npk_dir.text().strip()
        
        if not base_dir: self.show_msg("错误: 请先在右侧设置「本地 NPK 资源目录」"); return
            
        npk_path = os.path.join(base_dir, rel_path)
        if not os.path.exists(npk_path): self.show_msg(f"错误: 找不到文件 {npk_path}"); return
        
        cache_key = (npk_path, ogg_name)
        if cache_key in self._wav_cache and os.path.exists(self._wav_cache[cache_key]):
            self._exec_play(self._wav_cache[cache_key], 0, 9999); return

        try:
            if npk_path not in self._npk_cache:
                with open(npk_path, "rb") as f:
                    npk = NPK.open(f); npk.load_all()
                self._npk_cache[npk_path] = npk
            
            ogg_bytes = None
            for x in self._npk_cache[npk_path].files:
                if str(x.name) == ogg_name: ogg_bytes = bytes(x.data); break
                    
            if not ogg_bytes: raise FileNotFoundError("未找到该音频")
            
            out_wav = os.path.join(tempfile.gettempdir(), f"npk_{hash(cache_key)}.wav")
            _decode_ogg_to_wav(self.ffmpeg_path, ogg_bytes, out_wav)
            self._wav_cache[cache_key] = out_wav
            self._exec_play(out_wav, 0, 9999)
            
        except Exception as e: self.show_msg(f"提取播放失败: {e}")
    # ================= 替换页面相关功能 =================


    def show_table_menu(self, pos):
        """表格一的右键菜单触发"""
        if not self.table.selectedItems(): return
        
        menu = QMenu(self)
        action_add = menu.addAction("➡️ 添加到替换列表")
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        
        if action == action_add:
            added = 0
            # 获取所有被选中单元格所在的行号（去重）
            selected_rows = set(item.row() for item in self.table.selectedItems())
            
            for row in selected_rows:
                ogg_name = self.table.item(row, 4).text()
                # 获取隐藏在 NPK 列里的相对路径，方便后续在替换页播放
                rel_npk_path = self.table.item(row, 3).data(Qt.ItemDataRole.UserRole)
                
                # 传入路径，尝试添加
                if self.add_to_replacement(ogg_name, rel_npk_path):
                    added += 1
                    for col in range(5):
                        item = self.table.item(row, col)
                        if item: item.setBackground(QColor(16, 185, 129, 40)) # 变为浅绿色
            
            if added > 0:
                self.show_msg(f"成功将 {added} 个音频加入替换队列！请稍后在顶部切换到【替换页面】查看")
                # 删除了这行：self.tabs.setCurrentIndex(1) ，不再强制跳转

    def add_to_replacement(self, ogg_name, rel_npk_path):
        """添加到替换表的逻辑"""
        # 查重
        for i in range(self.rep_table.rowCount()):
            if self.rep_table.item(i, 0).text() == ogg_name: return False
            
        row = self.rep_table.rowCount()
        self.rep_table.insertRow(row)
        
        # 第 0 列：写入原音频名，并把 NPK 路径存进 UserRole，加上悬浮提示
        item_ogg = QTableWidgetItem(ogg_name)
        item_ogg.setData(Qt.ItemDataRole.UserRole, rel_npk_path)
        item_ogg.setToolTip("🎵 双击试听：原游戏音频")
        self.rep_table.setItem(row, 0, item_ogg)
        
        lbl_arrow = QLabel(" ➡️ ")
        lbl_arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.rep_table.setCellWidget(row, 1, lbl_arrow)
        
        # 第 2 列：本地文件列，加上悬浮提示
        item_local = QTableWidgetItem("[请选择替换文件...]")
        item_local.setForeground(QColor("#9ca3af"))
        item_local.setToolTip("🎵 双击试听：你指定的自定义音频")
        self.rep_table.setItem(row, 2, item_local)
        
        # 第 3 列：操作按钮区
        w_opts = QWidget()
        l_opts = QHBoxLayout(w_opts)
        l_opts.setContentsMargins(2, 2, 2, 2)
        l_opts.setSpacing(6)
        
        btn_slice = QPushButton("✂️ 选区")
        btn_slice.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_browse = QPushButton("📁 本地")
        btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_remove = QPushButton("❌ 移除")
        btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        
        btn_slice.clicked.connect(lambda _, n=ogg_name: self.fill_slice_replacement(n))
        btn_browse.clicked.connect(lambda _, n=ogg_name: self.browse_replacement(n))
        btn_remove.clicked.connect(lambda _, n=ogg_name: self.remove_replacement(n))
        
        l_opts.addWidget(btn_slice)
        l_opts.addWidget(btn_browse)
        l_opts.addWidget(btn_remove)
        self.rep_table.setCellWidget(row, 3, w_opts)
        
        self.update_rep_stats()
        return True

    def _get_rep_row_by_ogg(self, ogg_name):
        for i in range(self.rep_table.rowCount()):
            if self.rep_table.item(i, 0).text() == ogg_name: return i
        return -1

    def fill_slice_replacement(self, ogg_name):
        """【切片核心算法】瞬间截取波形内存放入当前目录下的临时切片文件"""
        row = self._get_rep_row_by_ogg(ogg_name)
        if row < 0: return
        
        sel_sec = self.rep_waveform.get_selection_seconds()
        if not sel_sec:
            self.show_msg("⚠️ 请先在上方的切片波形图中框选你要截取的声音片段！")
            return
            
        start_s, end_s = sel_sec
        samples = self.rep_waveform.get_selection_samples()
        sr = self.rep_waveform.sample_rate
        
        # 💡 核心修复：绝对防爆音限幅器 (Clipping Limiter)
        # 强制将所有溢出的浮点数削平在 [-1.0, 1.0] 之间，彻底消灭乘法溢出导致的“刺耳相位反转撕裂声”
        safe_samples = np.clip(samples, -1.0, 1.0)
        
        # 将安全的 Float32 内存数据瞬间转回标准 PCM 16bit 整型
        audio_int16 = (safe_samples * 32767.0).astype(np.int16)
        
        # 确保当前执行目录下有 temp_slices 文件夹
        temp_dir = os.path.abspath("./temp_slices")
        os.makedirs(temp_dir, exist_ok=True)
        
        # 写入隐蔽的临时切片 Wav 文件
        slice_path = os.path.join(temp_dir, f"slice_{int(time.time()*1000)}.wav")
        try:
            with wave.open(slice_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(audio_int16.tobytes())
                
            # 更新底层数据与高亮文字
            item = self.rep_table.item(row, 2)
            item.setText(f"[✂️ 切片: {start_s:.2f}s ~ {end_s:.2f}s]")
            item.setForeground(QColor("#10b981"))
            item.setData(Qt.ItemDataRole.UserRole, slice_path)
            
            self.update_rep_stats()
            self.show_msg(f"✅ 成功从视频中提取片段，并绑定至: {ogg_name}")
            
        except Exception as e:
            self.show_msg(f"❌ 切片导出失败: {e}")

    def browse_replacement(self, ogg_name):
        row = self._get_rep_row_by_ogg(ogg_name)
        if row < 0: return
        path, _ = QFileDialog.getOpenFileName(self, "选择你要替换的本地音频", "", "Audio Files (*.mp3 *.wav *.flac *.m4a *.ogg);;All Files (*)")
        if path:
            item = self.rep_table.item(row, 2)
            item.setText(path)
            item.setForeground(QColor("#e5e7eb"))
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.update_rep_stats()

    def remove_replacement(self, ogg_name):
        row = self._get_rep_row_by_ogg(ogg_name)
        if row >= 0:
            self.rep_table.removeRow(row)
            self.update_rep_stats()

    def update_rep_stats(self):
        total = self.rep_table.rowCount()
        ready = 0
        for i in range(total):
            item = self.rep_table.item(i, 2)
            # 只要内部存储了有效路径，或者不等于默认文本，即视为就绪
            if item.data(Qt.ItemDataRole.UserRole) or item.text() != "[请选择替换文件...]": 
                ready += 1
        
        self.lbl_rep_stats.setText(f"待打包音频数：{total} 个 / 已就绪：{ready} 个")
        # 必须所有条目都上传了文件才能打包
        self.btn_generate_npk.setEnabled(total > 0 and ready == total)

    def generate_custom_npk(self):
        items = {}
        for i in range(self.rep_table.rowCount()):
            ogg_name = self.rep_table.item(i, 0).text()
            
            # 优先读取由切片或浏览隐蔽存放的真实路径
            real_path = self.rep_table.item(i, 2).data(Qt.ItemDataRole.UserRole)
            if not real_path:
                real_path = self.rep_table.item(i, 2).text()
                
            items[ogg_name] = real_path
            
        out_path, _ = QFileDialog.getSaveFileName(self, "保存你的自定义 NPK 补丁", "sounds_custom_mod.npk", "NPK Files (*.npk)")
        if not out_path: return
        
        self.btn_generate_npk.setEnabled(False)
        self.lbl_status.setText("后台转码与 NPK 打包中，请稍候...")
        
        self.npk_worker = BuildNpkWorker(items, out_path, self.ffmpeg_path)
        self.npk_worker.progress.connect(self.lbl_status.setText)
        self.npk_worker.finished.connect(self.on_npk_generated)
        self.npk_worker.start()

    def on_npk_generated(self, success, msg):
        self.btn_generate_npk.setEnabled(True)
        if success:
            QMessageBox.information(self, "🎉 打包成功", f"NPK 生成成功！\n请将它放入 DNF 游戏目录下的 SoundPacks 文件夹中。\n\n保存路径：{msg}")
            self.lbl_status.setText("就绪")
            self.rep_table.setRowCount(0)
            self.update_rep_stats()
            # 👇👇👇 清理这俩临时文件夹 👇👇👇
            import shutil
            try: 
                shutil.rmtree("./temp_slices")
                shutil.rmtree("./temp_extracted_npk")
            except: pass
        else:
            QMessageBox.critical(self, "❌ 打包失败", f"生成 NPK 过程中发生错误：\n{msg}")
            self.lbl_status.setText("打包失败")
            
    # 👇 彻底替换原有的 closeEvent 函数
    def closeEvent(self, event):
        # 1. 瞬间隐藏主窗口，给用户“秒关”的极速体验
        self.hide()
        
        # 2. 停止 UI 高频刷新定时器
        if hasattr(self, 'play_timer'):
            self.play_timer.stop()

        # 3. 通知所有后台子线程准备停止（改用限时等待，绝不死锁！）
        if hasattr(self, 'dnf_thread') and self.dnf_thread.isRunning():
            self.dnf_thread.requestInterruption()
            self.dnf_thread.wait(200) # 只等200毫秒，等不到直接不管了

        if getattr(self, "trainer_worker", None) and self.trainer_worker.isRunning():
            self.trainer_worker.requestInterruption()
            self.trainer_worker.wait(300)

        # 强行打断其他可能正在跑的解析线程
        for worker_name in ['dec_worker', 'rep_dec_worker', 'id_worker', 'idx_worker', 'npk_worker']:
            worker = getattr(self, worker_name, None)
            if worker and worker.isRunning():
                worker.requestInterruption()
                worker.wait(100)

        # 4. 停止音频流占用
        self.stop_recording()
        self.stop_play()

        # 5. 清理垃圾文件夹（增加 ignore_errors=True，就算文件被占用报错也不会卡住退出流程）
        import shutil
        try: 
            shutil.rmtree(os.path.abspath("./temp_slices"), ignore_errors=True)
            shutil.rmtree(os.path.abspath("./temp_extracted_npk"), ignore_errors=True)
        except: pass
        
        event.accept()

        # 6. 【终极杀手锏】
        # 由于我们用了 multiprocessing 多进程池和 SciPy C层拓展，
        # Python 解释器在自行销毁回收内存时极容易被僵尸线程锁死。
        # 这里直接调用 OS 级系统接口，瞬间强制干掉当前进程的一切残留！
        os._exit(0)

if __name__ == "__main__":
    multiprocessing.freeze_support()
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())