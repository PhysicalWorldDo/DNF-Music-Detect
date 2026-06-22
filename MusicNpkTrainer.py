import os
import hashlib
import sqlite3
import subprocess
import sys
import time
import concurrent.futures as cf
import multiprocessing
from dataclasses import dataclass
from typing import Iterable, Optional

import numpy as np
from scipy import signal, ndimage

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QTextEdit,
    QFileDialog, QProgressBar, QFrame, QGridLayout, QMessageBox
)
from PyQt6.QtCore import pyqtSignal, QThread
from PyQt6.QtGui import QTextCursor

try:
    from pydnfex.npk import NPK
except Exception:
    NPK = None


FIXED_SAMPLE_RATE = 22050
FIXED_FAN_VALUE = 15
FIXED_NEIGHBORHOOD_SIZE = 15


@dataclass(frozen=True)
class TrainerConfig:
    ffmpeg_path: str
    npk_dir: str
    out_index: str
    workers: int

def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))

def _find_ffmpeg(explicit_path: Optional[str] = None) -> str:
    if explicit_path:
        p = _abs(explicit_path)
        if os.path.isfile(p): return p
    candidates = [
        os.path.join(os.getcwd(), "ffmpeg.exe"),
        os.path.join(os.path.dirname(_abs(__file__)), "ffmpeg.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c): return c
    return "ffmpeg"

def _ensure_db(conn: sqlite3.Connection) -> None:
    # 删除旧版本的不兼容表
    
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS npk_files (
            npk_path TEXT PRIMARY KEY, file_size INTEGER NOT NULL,
            mtime REAL NOT NULL, ogg_list_hash TEXT NOT NULL, updated_at REAL NOT NULL
        )
    """)
    # 音乐元数据表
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
    # 哈希指纹表 (核心倒排索引)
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
    root_dir = _abs(root_dir)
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
    proc = subprocess.run(cmd, input=ogg_bytes, capture_output=True)
    if proc.returncode != 0: raise RuntimeError("ffmpeg decode failed")
    if not proc.stdout: return np.zeros((0,), dtype=np.float32)
    return np.frombuffer(proc.stdout, dtype="<f4")

def _fingerprint_ogg_job(ffmpeg_path: str, ogg_name: str, ogg_bytes: bytes):
    samples = _decode_ogg_to_f32mono(ffmpeg_path, ogg_bytes, FIXED_SAMPLE_RATE)
    duration = float(samples.size) / float(FIXED_SAMPLE_RATE) if samples.size else 0.0
    hash_pairs = fingerprint_audio_shazam(samples, FIXED_SAMPLE_RATE, FIXED_FAN_VALUE, FIXED_NEIGHBORHOOD_SIZE)
    return ogg_name, len(ogg_bytes), duration, hash_pairs

# ==================== Shazam 核心算法 ====================

def get_2d_peaks(arr2d, neighborhood_size=15, amp_min_percentile=75):
    """提取频谱图的 2D 局部极大值 (Constellation Map)"""
    local_max = ndimage.maximum_filter(arr2d, size=neighborhood_size) == arr2d
    background = (arr2d == 0)
    eroded_background = ndimage.binary_erosion(background, structure=np.ones((1,1)))
    detected_peaks = local_max ^ eroded_background
    
    amps = arr2d[detected_peaks]
    if amps.size == 0:
        return np.array([]), np.array([])
        
    # 过滤掉能量较低的噪音点
    amp_min = np.percentile(amps, amp_min_percentile)
    freqs, times = np.where(detected_peaks & (arr2d > amp_min))
    return freqs, times

def generate_hashes(freqs, times, fan_value=15):
    """生成组合哈希 (Combinatorial Hashing)"""
    sort_idx = np.argsort(times)
    freqs, times = freqs[sort_idx], times[sort_idx]
    
    hashes = []
    num_peaks = len(freqs)
    for i in range(num_peaks):
        f1, t1 = freqs[i], times[i]
        # 向前看 fan_value 个特征点进行组合
        for j in range(1, fan_value + 1):
            if i + j < num_peaks:
                f2, t2 = freqs[i + j], times[i + j]
                t_delta = t2 - t1
                # 约束时间差，防止哈希爆炸和无意义匹配
                if 1 <= t_delta <= 100:
                    # 将 Freq1(9位), Freq2(9位), DeltaTime(14位) 压缩为一个 32位 整数
                    h = ((int(f1) & 0x1FF) << 23) | ((int(f2) & 0x1FF) << 14) | (int(t_delta) & 0x3FFF)
                    hashes.append((h, int(t1)))
    return hashes

def fingerprint_audio_shazam(samples: np.ndarray, sample_rate: int, fan_value=15, neighborhood=15):
    """生成音频指纹数组"""
    if samples.size == 0:
        return []

    y = samples.astype(np.float32)
    y = y - np.mean(y)
    peak = np.max(np.abs(y))
    if peak > 0:
        y = y / peak

    # 1. 计算 STFT 频谱图
    f, t, Sxx = signal.spectrogram(y, fs=sample_rate, nperseg=1024, noverlap=512, nfft=1024)
    # 转换为分贝(dB)刻度
    Sxx_log = 10 * np.log10(np.maximum(Sxx, 1e-10))
    
    # 2. 提取星座图峰值
    freqs, times = get_2d_peaks(Sxx_log, neighborhood_size=neighborhood)
    
    # 3. 生成哈希对
    return generate_hashes(freqs, times, fan_value=fan_value)

def _hash_ogg_list(names: list[str]) -> str:
    return hashlib.sha1("\n".join(sorted(names)).encode("utf-8", errors="ignore")).hexdigest()

def _get_npk_meta(abs_path: str) -> tuple[int, float]:
    st = os.stat(abs_path)
    return int(st.st_size), float(st.st_mtime)

class TrainerWorker(QThread):
    log_sig = pyqtSignal(str)
    progress_sig = pyqtSignal(int, int)
    finished_sig = pyqtSignal(int, int, int)
    error_sig = pyqtSignal(str)

    def __init__(self, cfg: TrainerConfig):
        super().__init__()
        self.cfg = cfg

    def run(self):
        if NPK is None:
            self.error_sig.emit("缺少 pydnfex，请先安装: pip install pydnfex")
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
                
                # 🚀 核心改动：计算相对文件名（例如 sounds_amb.npk 或 subdir/sounds.npk）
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

            # 检查是否需要更新（使用相对路径做主键）
            row = conn.execute("SELECT file_size, mtime, ogg_list_hash FROM npk_files WHERE npk_path=?", (rel_path,)).fetchone()
            cnt = conn.execute("SELECT COUNT(1) FROM songs WHERE npk_path=?", (rel_path,)).fetchone()
            
            need_process = True
            if row and cnt and int(cnt[0]) > 0:
                if int(row[0]) == file_size and float(row[1]) == mtime and str(row[2]) == ogg_list_hash:
                    need_process = False

            if not need_process:
                return 0, 0, 0

            # 清理消失的 ogg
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
                if self.isInterruptionRequested():
                    break
                ogg_name = str(ogg.name)
                ogg_bytes = bytes(ogg.data)
                ogg_size = len(ogg_bytes)
                if ogg_name in existing_sizes and existing_sizes[ogg_name][1] == ogg_size:
                    continue
                work_items.append((ogg_name, ogg_bytes))

            results = []
            workers = int(self.cfg.workers) if self.cfg.workers else 1
            if workers > 1 and len(work_items) > 1:
                mp_ctx = multiprocessing.get_context("spawn")
                with cf.ProcessPoolExecutor(max_workers=workers, mp_context=mp_ctx) as ex:
                    futs = [
                        ex.submit(
                            _fingerprint_ogg_job,
                            self.cfg.ffmpeg_path,
                            ogg_name,
                            ogg_bytes,
                        )
                        for ogg_name, ogg_bytes in work_items
                    ]
                    for fut in cf.as_completed(futs):
                        if self.isInterruptionRequested():
                            ex.shutdown(cancel_futures=True)
                            break
                        results.append(fut.result())
            else:
                for ogg_name, ogg_bytes in work_items:
                    if self.isInterruptionRequested():
                        break
                    results.append(
                        _fingerprint_ogg_job(
                            self.cfg.ffmpeg_path,
                            ogg_name,
                            ogg_bytes,
                        )
                    )

            for ogg_name, ogg_size, duration, hash_pairs in results:
                if ogg_name in existing_sizes:
                    song_id = existing_sizes[ogg_name][0]
                    conn.execute("UPDATE songs SET ogg_size=?, duration=? WHERE id=?", (ogg_size, duration, song_id))
                    conn.execute("DELETE FROM hashes WHERE song_id=?", (song_id,))
                    updated += 1
                else:
                    cur = conn.execute(
                        "INSERT INTO songs (npk_path, ogg_name, ogg_size, duration) VALUES (?, ?, ?, ?)",
                        (rel_path, ogg_name, ogg_size, duration),
                    )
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

class TrainerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.worker = None
        self.init_ui()

    def init_ui(self):
        self.setWindowTitle("DNF Music NPK Trainer")
        self.resize(750, 600)
        self.setStyleSheet("""
            QWidget { background-color: #0b0f14; color: #e5e7eb; font-family: 'Segoe UI'; font-size: 13px; }
            QPushButton { background-color: #1f2937; border: 1px solid #374151; padding: 6px 16px; border-radius: 4px; font-weight: bold; }
            QPushButton:hover { background-color: #374151; }
            QPushButton:disabled { background-color: #111827; color: #6b7280; border: 1px solid #1f2937; }
            QPushButton#primary { background-color: #0284c7; color: white; border: none; }
            QPushButton#primary:hover { background-color: #0369a1; }
            QPushButton#primary:disabled { background-color: #0c4a6e; color: #7dd3fc; }
            QPushButton#danger { background-color: #b91c1c; color: white; border: none; }
            QPushButton#danger:hover { background-color: #991b1b; }
            QLineEdit { background-color: #1f2937; border: 1px solid #374151; padding: 6px; border-radius: 4px; }
            QTextEdit { background-color: #12181f; border: 1px solid #374151; padding: 6px; border-radius: 4px; font-family: 'Consolas', monospace; }
            QProgressBar { border: 1px solid #374151; border-radius: 4px; text-align: center; background-color: #1f2937; color: white; }
            QProgressBar::chunk { background-color: #0284c7; border-radius: 3px; }
            QFrame#card { background-color: #0f141a; border-radius: 8px; border: 1px solid #1f2937; }
            QLabel#header { font-size: 16px; font-weight: bold; color: #38bdf8; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        lbl_title = QLabel("🎵 DNF 音频指纹训练工具")
        lbl_title.setObjectName("header")
        main_layout.addWidget(lbl_title)

        path_card = QFrame(); path_card.setObjectName("card")
        path_layout = QGridLayout(path_card)
        
        self.edit_npk_dir = QLineEdit()
        self.edit_npk_dir.setPlaceholderText("选择包含 .npk 文件的目录 (数据库只会保存基于此目录的相对名称)")
        btn_browse_npk = QPushButton("浏览..."); btn_browse_npk.clicked.connect(self.browse_npk_dir)

        self.edit_out_index = QLineEdit("dnf_music_index.sqlite")
        btn_browse_db = QPushButton("浏览..."); btn_browse_db.clicked.connect(self.browse_db_path)

        path_layout.addWidget(QLabel("NPK 目标路径:"), 0, 0)
        path_layout.addWidget(self.edit_npk_dir, 0, 1)
        path_layout.addWidget(btn_browse_npk, 0, 2)
        path_layout.addWidget(QLabel("输出索引文件:"), 1, 0)
        path_layout.addWidget(self.edit_out_index, 1, 1)
        path_layout.addWidget(btn_browse_db, 1, 2)
        main_layout.addWidget(path_card)

        cfg_card = QFrame(); cfg_card.setObjectName("card")
        cfg_layout = QGridLayout(cfg_card)
        self.edit_workers = QLineEdit("1")
        
        cfg_layout.addWidget(QLabel("进程数:"), 0, 0)
        cfg_layout.addWidget(self.edit_workers, 0, 1)
        
        main_layout.addWidget(cfg_card)

        action_layout = QHBoxLayout()
        self.btn_start = QPushButton("开始训练"); self.btn_start.setObjectName("primary"); self.btn_start.clicked.connect(self.start_training)
        self.btn_stop = QPushButton("中止训练"); self.btn_stop.setObjectName("danger"); self.btn_stop.setEnabled(False); self.btn_stop.clicked.connect(self.stop_training)
        self.progress_bar = QProgressBar(); self.progress_bar.setValue(0)
        
        action_layout.addWidget(self.btn_start); action_layout.addWidget(self.btn_stop); action_layout.addWidget(self.progress_bar, stretch=1)
        main_layout.addLayout(action_layout)

        self.console = QTextEdit(); self.console.setReadOnly(True)
        main_layout.addWidget(self.console, stretch=1)

    def browse_npk_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择包含 NPK 文件的目录")
        if path: self.edit_npk_dir.setText(path)

    def browse_db_path(self):
        path, _ = QFileDialog.getSaveFileName(self, "选择/创建索引文件", "dnf_music_index.sqlite", "SQLite DB (*.sqlite *.db)")
        if path: self.edit_out_index.setText(path)

    def log_msg(self, msg: str):
        self.console.append(msg)
        self.console.moveCursor(QTextCursor.MoveOperation.End)

    def update_progress(self, current: int, total: int):
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(current)

    def start_training(self):
        if not self.edit_npk_dir.text() or not self.edit_out_index.text():
            QMessageBox.warning(self, "警告", "请填写完整的路径！")
            return
        self.console.clear()
        self.btn_start.setEnabled(False); self.btn_stop.setEnabled(True)
        
        try:
            workers = int((self.edit_workers.text() or "").strip() or "1")
        except Exception:
            workers = 1
        workers = max(1, workers)

        cfg = TrainerConfig(
            ffmpeg_path=_find_ffmpeg(), npk_dir=self.edit_npk_dir.text().strip(),
            out_index=self.edit_out_index.text().strip(),
            workers=workers
        )
        self.worker = TrainerWorker(cfg)
        self.worker.log_sig.connect(self.log_msg); self.worker.progress_sig.connect(self.update_progress)
        self.worker.finished_sig.connect(self.on_training_finished); self.worker.error_sig.connect(self.on_training_error)
        self.worker.start()

    def stop_training(self):
        if self.worker:
            self.btn_stop.setEnabled(False)
            self.log_msg("\n[ 系统 ] 等待当前文件结束并安全中断...")
            self.worker.requestInterruption()

    def on_training_finished(self, ins, upd, dele):
        self.log_msg(f"\n✅ 训练结束！ 新增 {ins} | 更新 {upd} | 删除 {dele}")
        self.btn_start.setEnabled(True); self.btn_stop.setEnabled(False)

    def on_training_error(self, err_msg):
        self.log_msg(f"\n❌ 发生严重错误:\n{err_msg}")
        self.btn_start.setEnabled(True); self.btn_stop.setEnabled(False)

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption()
            self.worker.wait(2000)
        event.accept()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = TrainerWindow()
    window.show()
    sys.exit(app.exec())
