import json
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _safe_read_json(path: str) -> dict[str, Any]:
    try:
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _safe_write_json(path: str, obj: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(_abs(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _detect_backend_candidates(base_dir: str) -> list[str]:
    base_dir = _abs(base_dir)
    candidates: list[str] = []
    direct = [
        os.path.join(base_dir, "DNFMusicDetect.exe"),
        os.path.join(base_dir, "MusicNpkTool.exe"),
        os.path.join(base_dir, "MusicNpkTool.dist", "DNFMusicDetect.exe"),
        os.path.join(base_dir, "MusicNpkTool.dist", "MusicNpkTool.exe"),
        os.path.join(base_dir, "dist", "DNFMusicDetect.exe"),
        os.path.join(base_dir, "dist", "MusicNpkTool.exe"),
    ]
    for p in direct:
        if os.path.isfile(p):
            candidates.append(p)
    return candidates


@dataclass(frozen=True)
class BackendConfig:
    exe_path: str

    @property
    def work_dir(self) -> str:
        return os.path.dirname(_abs(self.exe_path))

    @property
    def settings_path(self) -> str:
        return os.path.join(self.work_dir, "music_tool_settings.json")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("DNF Music Tool - UI Shell (Open Source)")
        if os.path.exists("icon.ico"):
            self.setWindowIcon(QIcon("icon.ico"))
        self.resize(920, 620)

        self._backend: Optional[BackendConfig] = None
        self._backend_proc: Optional[subprocess.Popen] = None

        self._init_ui()
        self._auto_detect_backend()
        self._load_settings_into_ui()

    def _init_ui(self) -> None:
        self.setStyleSheet(
            """
            QWidget { background-color: #0b0f14; color: #e5e7eb; font-family: 'Segoe UI'; }
            QLineEdit { background-color: #1f2937; border: 1px solid #374151; padding: 6px; border-radius: 4px; }
            QPushButton { background-color: #1f2937; border: 1px solid #374151; padding: 6px 12px; border-radius: 4px; }
            QPushButton:hover { background-color: #374151; }
            QPushButton:disabled { background-color: #111827; color: #6b7280; border: 1px solid #1f2937; }
            QPushButton#primary { background-color: #0284c7; border: none; }
            QPushButton#primary:hover { background-color: #0369a1; }
            QFrame#card { background-color: #0f141a; border-radius: 8px; border: 1px solid #1f2937; }
            QTabBar::tab { background-color: #1f2937; color: #9ca3af; padding: 8px 18px; border-radius: 4px; margin-right: 8px; margin-bottom: 10px; font-weight: bold; }
            QTabBar::tab:selected { background-color: #0284c7; color: #ffffff; }
            QTabWidget::pane { border: none; background: transparent; }
            """
        )

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        header = QFrame()
        header.setObjectName("card")
        header_layout = QHBoxLayout(header)
        header_layout.addWidget(QLabel("工具启动壳（仅负责启动/写入配置，不包含核心逻辑）"))
        header_layout.addStretch()
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setStyleSheet("color: #10b981;")
        header_layout.addWidget(self.lbl_status)
        root.addWidget(header)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, stretch=1)

        tab_launch = QWidget()
        self.tabs.addTab(tab_launch, "🚀 启动")
        self._init_launch_tab(tab_launch)

        tab_settings = QWidget()
        self.tabs.addTab(tab_settings, "⚙️ 配置")
        self._init_settings_tab(tab_settings)

        tab_about = QWidget()
        self.tabs.addTab(tab_about, "ℹ️ 关于")
        self._init_about_tab(tab_about)

    def _init_launch_tab(self, w: QWidget) -> None:
        layout = QVBoxLayout(w)
        layout.setContentsMargins(0, 10, 0, 0)

        card = QFrame()
        card.setObjectName("card")
        g = QGridLayout(card)

        self.edit_backend_exe = QLineEdit()
        self.edit_backend_exe.setPlaceholderText("选择后端程序 EXE（例如：DNFMusicDetect.exe）")
        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(self._browse_backend_exe)

        self.btn_save_and_launch = QPushButton("保存配置并启动")
        self.btn_save_and_launch.setObjectName("primary")
        self.btn_save_and_launch.clicked.connect(self._save_and_launch)

        self.btn_launch_only = QPushButton("仅启动（不改配置）")
        self.btn_launch_only.clicked.connect(self._launch_only)

        self.chk_hide_shell = QCheckBox("启动后隐藏壳子窗口")
        self.chk_hide_shell.setChecked(True)

        self.btn_open_backend_dir = QPushButton("打开后端目录")
        self.btn_open_backend_dir.clicked.connect(self._open_backend_dir)

        g.addWidget(QLabel("后端程序:"), 0, 0)
        g.addWidget(self.edit_backend_exe, 0, 1)
        g.addWidget(btn_browse, 0, 2)
        g.addWidget(self.chk_hide_shell, 1, 1)

        h = QHBoxLayout()
        h.addWidget(self.btn_save_and_launch)
        h.addWidget(self.btn_launch_only)
        h.addStretch()
        h.addWidget(self.btn_open_backend_dir)
        g.addLayout(h, 2, 0, 1, 3)

        layout.addWidget(card)
        layout.addStretch()

    def _init_settings_tab(self, w: QWidget) -> None:
        layout = QVBoxLayout(w)
        layout.setContentsMargins(0, 10, 0, 0)

        card = QFrame()
        card.setObjectName("card")
        g = QGridLayout(card)

        self.edit_npk_dir = QLineEdit()
        self.edit_npk_dir.setPlaceholderText("DNF\\SoundPacks 目录（包含大量 .npk）")
        btn_pick_npk = QPushButton("选择目录...")
        btn_pick_npk.clicked.connect(self._browse_npk_dir)

        self.edit_index_path = QLineEdit()
        self.edit_index_path.setPlaceholderText("dnf_music_index.sqlite（识别用索引库）")
        btn_pick_index = QPushButton("选择文件...")
        btn_pick_index.clicked.connect(self._browse_index_file)

        self.edit_topn = QLineEdit()
        self.edit_topn.setPlaceholderText("20")
        self.edit_thresh = QLineEdit()
        self.edit_thresh.setPlaceholderText("15")

        self.chk_save_recording = QCheckBox("保存录音到 ./recordings")
        self.chk_save_recording.setChecked(True)

        self.btn_save_settings = QPushButton("保存配置（写入后端 settings 文件）")
        self.btn_save_settings.setObjectName("primary")
        self.btn_save_settings.clicked.connect(self._save_settings_only)

        self.btn_reload_settings = QPushButton("从后端配置读取并刷新")
        self.btn_reload_settings.clicked.connect(self._load_settings_into_ui)

        g.addWidget(QLabel("NPK 资源目录:"), 0, 0)
        g.addWidget(self.edit_npk_dir, 0, 1)
        g.addWidget(btn_pick_npk, 0, 2)

        g.addWidget(QLabel("索引库(SQLite):"), 1, 0)
        g.addWidget(self.edit_index_path, 1, 1)
        g.addWidget(btn_pick_index, 1, 2)

        g.addWidget(QLabel("Top N:"), 2, 0)
        g.addWidget(self.edit_topn, 2, 1)
        g.addWidget(QLabel("最低哈希量:"), 3, 0)
        g.addWidget(self.edit_thresh, 3, 1)
        g.addWidget(self.chk_save_recording, 4, 1)

        h = QHBoxLayout()
        h.addWidget(self.btn_save_settings)
        h.addWidget(self.btn_reload_settings)
        h.addStretch()
        g.addLayout(h, 5, 0, 1, 3)

        layout.addWidget(card)
        layout.addStretch()

    def _init_about_tab(self, w: QWidget) -> None:
        layout = QVBoxLayout(w)
        layout.setContentsMargins(0, 10, 0, 0)

        card = QFrame()
        card.setObjectName("card")
        v = QVBoxLayout(card)

        t1 = QLabel("这是一个 UI 启动壳：开源部分仅包含界面与配置写入/启动逻辑。")
        t2 = QLabel("核心识别/打包逻辑位于后端程序中，本壳子不会包含或导出核心源码。")
        t3 = QLabel("提示：壳子会把配置写到后端目录下的 music_tool_settings.json，后端会自动读取。")

        for t in (t1, t2, t3):
            t.setWordWrap(True)
            t.setStyleSheet("color: #9ca3af; font-size: 13px;")
            v.addWidget(t)

        v.addStretch()
        layout.addWidget(card)
        layout.addStretch()

    def _set_status(self, text: str, ok: bool = True) -> None:
        self.lbl_status.setText(text)
        self.lbl_status.setStyleSheet("color: #10b981;" if ok else "color: #ef4444;")

    def _browse_backend_exe(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择后端 EXE", "", "Executable (*.exe);;All Files (*)")
        if path:
            self.edit_backend_exe.setText(path)
            self._backend = BackendConfig(path)
            self._load_settings_into_ui()

    def _browse_npk_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择 SoundPacks 目录")
        if path:
            self.edit_npk_dir.setText(path)

    def _browse_index_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择索引文件", "", "SQLite (*.sqlite *.sqlite3 *.db);;All Files (*)")
        if path:
            self.edit_index_path.setText(path)

    def _auto_detect_backend(self) -> None:
        candidates = _detect_backend_candidates(os.getcwd())
        if candidates:
            self.edit_backend_exe.setText(candidates[0])
            self._backend = BackendConfig(candidates[0])
            self._set_status(f"已自动找到后端：{os.path.basename(candidates[0])}", ok=True)
        else:
            self._set_status("未自动找到后端，请在“启动”页手动选择 EXE", ok=False)

    def _ensure_backend(self) -> Optional[BackendConfig]:
        exe_path = self.edit_backend_exe.text().strip()
        if exe_path:
            self._backend = BackendConfig(exe_path)
        if not self._backend or not os.path.isfile(self._backend.exe_path):
            QMessageBox.warning(self, "提示", "请先选择正确的后端 EXE。")
            return None
        return self._backend

    def _load_settings_into_ui(self) -> None:
        backend = self._ensure_backend()
        if not backend:
            return
        data = _safe_read_json(backend.settings_path)
        self.edit_npk_dir.setText(str(data.get("npk_dir", "")))
        self.edit_index_path.setText(str(data.get("last_index_path", "")))
        self.edit_topn.setText(str(data.get("topn", 20)))
        self.edit_thresh.setText(str(data.get("thresh", 15)))
        self.chk_save_recording.setChecked(bool(data.get("save_recording", True)))
        self._set_status("已从后端配置读取", ok=True)

    def _collect_settings_from_ui(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        npk_dir = self.edit_npk_dir.text().strip()
        if npk_dir:
            data["npk_dir"] = npk_dir
        idx_path = self.edit_index_path.text().strip()
        if idx_path:
            data["last_index_path"] = idx_path
        try:
            topn = int((self.edit_topn.text().strip() or "20"))
            data["topn"] = max(1, topn)
        except Exception:
            pass
        try:
            thresh = int((self.edit_thresh.text().strip() or "15"))
            data["thresh"] = max(0, thresh)
        except Exception:
            pass
        data["save_recording"] = bool(self.chk_save_recording.isChecked())
        return data

    def _save_settings_only(self) -> None:
        backend = self._ensure_backend()
        if not backend:
            return
        existing = _safe_read_json(backend.settings_path)
        merged = dict(existing)
        merged.update(self._collect_settings_from_ui())
        try:
            _safe_write_json(backend.settings_path, merged)
            self._set_status("配置已写入后端 settings 文件", ok=True)
        except Exception as e:
            self._set_status(f"写入失败：{e}", ok=False)

    def _launch_backend(self) -> bool:
        backend = self._ensure_backend()
        if not backend:
            return False
        try:
            self._backend_proc = subprocess.Popen(
                [backend.exe_path],
                cwd=backend.work_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._set_status("后端已启动", ok=True)
            return True
        except Exception as e:
            QMessageBox.critical(self, "启动失败", f"无法启动后端：\n{e}")
            self._set_status("启动失败", ok=False)
            return False

    def _save_and_launch(self) -> None:
        self._save_settings_only()
        if self._launch_backend() and self.chk_hide_shell.isChecked():
            self.hide()

    def _launch_only(self) -> None:
        if self._launch_backend() and self.chk_hide_shell.isChecked():
            self.hide()

    def _open_backend_dir(self) -> None:
        backend = self._ensure_backend()
        if not backend:
            return
        try:
            os.startfile(backend.work_dir)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())
