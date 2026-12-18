#!/usr/bin/env python3
"""Basalt-O-Matic - AI services manager (Basalt) for KDE Plasma.

Starts / stops / monitors basalt, edits its config,
searches and downloads basalt models from Hugging Face.
"""
from __future__ import annotations

import atexit
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

from PySide6.QtCore import (Qt, QProcess, QThread, QTimer, QFileSystemWatcher,
                            Signal, Slot, QByteArray, QRectF)
# QLocalServer lives in QtNetwork in PySide6 6.12
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtDBus import QDBusConnection, QDBusMessage
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap, QBrush, QGuiApplication
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton,
    QRadioButton, QSpinBox, QStatusBar, QSystemTrayIcon, QTabWidget,
    QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget, QWizard,
    QWizardPage,
)

import appconfig
import config_editor
import config_fields
import config_labels
import huggingface
import i18n
import systemstats
from i18n import t as _t
from downloader import DownloadWorker, _fmt_bytes
from monitor import Monitor
from services import (
    ServiceProcess, build_services, find_pid_on_port, port_occupant,
)
from updater import (
    BasaltUpdater, default_config_template, platform_key,
    read_installed_version,
)


def _choose_dir(parent, caption: str, start: str) -> str:
    """Folder picker : the manually typed path is accepted and,
    if it does not exist, created."""
    d = QFileDialog.getExistingDirectory(parent, caption, start)
    if d:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    return d


APP_NAME = "Basalt-O-Matic"
APP_VERSION = "1.1.3"

COLOR_GREEN = "#2ecc71"
COLOR_RED = "#e74c3c"
COLOR_ORANGE = "#f39c12"
COLOR_GREY = "#7f8c8d"

# log history re-read on first attach to a log file
MAX_LOG_BACKLOG = 1 << 20  # 1 MiB


# --------------------------------------------------------------------- icons

def make_dot_icon(color: str, size: int = 24) -> QIcon:
    """Colored circular icon (status dot)."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(color))
    p.setPen(Qt.NoPen)
    p.drawEllipse(2, 2, size - 4, size - 4)
    p.end()
    return QIcon(pm)


_STATUS_ICONS_CACHE: dict[str, QIcon] = {}


def status_icon(state: str) -> QIcon:
    """Status icon, cached (created after QApplication)."""
    if not _STATUS_ICONS_CACHE:
        _STATUS_ICONS_CACHE.update({
            "stopped": make_dot_icon(COLOR_GREY),
            "starting": make_dot_icon(COLOR_ORANGE),
            "running": make_dot_icon(COLOR_GREEN),
            "stopping": make_dot_icon(COLOR_ORANGE),
        })
    return _STATUS_ICONS_CACHE[state]


STATUS_COLORS = {
    "stopped": COLOR_GREY,
    "starting": COLOR_ORANGE,
    "running": COLOR_GREEN,
    "stopping": COLOR_ORANGE,
}


# Colored parts of the central section (AI sphere + circuit) of the
# systray symbol, per basalt state : (light gradient, mid, dark, circuit).
# The four original values are those of icons/basalt-o-matic-tray.svg
# (green variant) : they are replaced when reading the SVG.
TRAY_SVG_ORIGINAL = ("#7bf1a8", "#2ecc71", "#148f4d", "#0b3d24")
TRAY_CENTER_COLORS = {
    "running": ("#7bf1a8", "#2ecc71", "#148f4d", "#0b3d24"),   # green : running
    "stopped": ("#f5a9a9", "#e74c3c", "#8f1414", "#3d0b0b"),   # red : stopped
    "starting": ("#f8dca8", "#f39c12", "#8f5a14", "#3d240b"),  # orange : transition
    "stopping": ("#f8dca8", "#f39c12", "#8f5a14", "#3d240b"),
}

_TRAY_ICONS_CACHE: dict[str, QIcon] = {}


def make_tray_icon(state: str, size: int = 48) -> QIcon:
    """Systray icon : the fixed symbol, whose central part (AI sphere)
    is colored according to the basalt state - green when running, red
    when stopped (orange during start/stop). Cached per state."""
    if state in _TRAY_ICONS_CACHE:
        return _TRAY_ICONS_CACHE[state]
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    icon_path = os.path.join(base, "icons", "basalt-o-matic-tray.svg")
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    renderer = None
    try:
        with open(icon_path, encoding="utf-8") as f:
            svg = f.read()
        for old, new in zip(TRAY_SVG_ORIGINAL, TRAY_CENTER_COLORS[state]):
            svg = svg.replace(old, new)
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    except OSError:
        renderer = None
    if renderer is None or not renderer.isValid():
        # fallback : original symbol (green), never blocking
        pm = QIcon(icon_path).pixmap(size, size)
    else:
        p = QPainter(pm)
        renderer.render(p, QRectF(0, 0, size, size))
        p.end()
    icon = QIcon(pm)
    _TRAY_ICONS_CACHE[state] = icon
    return icon


# ------------------------------------------------------------------ workers

class HfSearchWorker(QThread):
    finished_ok = Signal(list)
    finished_err = Signal(str)

    def __init__(self, query: str, limit: int = 100, parent=None):
        super().__init__(parent)
        self.query = query
        self.limit = limit

    def run(self):
        try:
            results = huggingface.search_basalt_models(self.query,
                                                       limit=self.limit)
            self.finished_ok.emit(results)
        except Exception as e:  # noqa: BLE001
            self.finished_err.emit(str(e))


# ---------------------------------------------------------------- tabs

class ControllerTab(QWidget):
    """Controller tab : start / stop / restart, logs."""

    def __init__(self, procs: dict[str, ServiceProcess], parent=None):
        super().__init__(parent)
        self.procs = procs
        lay = QVBoxLayout(self)

        self.status_dots: dict[str, QLabel] = {}
        for key, sp in procs.items():
            row = QFrame()
            row.setFrameShape(QFrame.StyledPanel)
            rl = QHBoxLayout(row)

            dot = QLabel()
            dot.setPixmap(status_icon(sp.state).pixmap(18, 18))
            rl.addWidget(dot)
            self.status_dots[key] = dot

            name = QLabel(f"<b>{sp.service.name}</b>")
            rl.addWidget(name)

            state_lbl = QLabel(_t("status_" + sp.state))
            state_lbl.setObjectName("stateLabel")
            rl.addWidget(state_lbl)
            sp._state_label = state_lbl

            rl.addStretch(1)

            btn_start = QPushButton(_t("start"))
            btn_stop = QPushButton(_t("stop"))
            btn_restart = QPushButton(_t("restart"))
            btn_stop.setToolTip(_t("stop"))
            rl.addWidget(btn_start)
            rl.addWidget(btn_stop)
            rl.addWidget(btn_restart)
            sp._btn_start = btn_start
            sp._btn_stop = btn_stop
            sp._btn_restart = btn_restart

            btn_start.clicked.connect(lambda _, k=key: self._start(k))
            btn_stop.clicked.connect(lambda _, k=key: self._stop(k))
            btn_restart.clicked.connect(lambda _, k=key: self._restart(k))

            sp.state_changed.connect(lambda s, k=key: self._on_state(k, s))
            rl.addWidget(QLabel(f"<small>port {sp.service.port or '-'}</small>"))
            lay.addWidget(row)

        lay.addWidget(QLabel(
            _t("logs")
        ))
        self.logs = QTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setAcceptRichText(False)
        # monospace font : ASCII art banners (basalt)
        # must keep their proportions, as in a terminal
        logs_font = self.logs.font()
        logs_font.setFamily("monospace")
        logs_font.setPointSize(9)
        self.logs.setFont(logs_font)
        lay.addWidget(self.logs, 1)

        log_btns = QHBoxLayout()
        btn_copy = QPushButton(_t("copy_logs"))
        btn_copy.setToolTip(_t("copy_logs"))
        btn_copy.clicked.connect(self._copy_last_logs)
        btn_clear = QPushButton(_t("clear_logs"))
        btn_clear.clicked.connect(self.logs.clear)
        log_btns.addStretch(1)
        log_btns.addWidget(btn_copy)
        log_btns.addWidget(btn_clear)
        lay.addLayout(log_btns)

        # initial button state (services stopped)
        for sp in procs.values():
            sp._btn_start.setEnabled(True)
            sp._btn_stop.setEnabled(False)
            sp._btn_restart.setEnabled(False)

        for key, sp in procs.items():
            sp.output_line.connect(self._append_log)

        # tail of external services' logs (if their stdout/stderr
        # points to a readable file) + explanation message.
        self._log_tails: dict[str, object] = {}
        self._log_hint_shown = False
        self.log_timer = QTimer(self)
        self.log_timer.setInterval(1500)
        self.log_timer.timeout.connect(self._poll_external_logs)
        self.log_timer.start()
        QTimer.singleShot(0, self._maybe_show_log_hint)

    def _maybe_show_log_hint(self):
        """Explains why the log may be empty at startup."""
        if self._log_hint_shown:
            return
        self._log_hint_shown = True
        external = any(
            sp.is_externally_managed() for sp in self.procs.values()
        )
        if external:
            self.logs.append(_t("logs_external_hint"))

    def _external_log_targets(self) -> dict[str, str | None]:
        """For each externally managed service, log file if determinable."""
        from services import find_pid_on_port

        targets: dict[str, str | None] = {}
        for key, sp in self.procs.items():
            if sp._proc is not None:  # started by the app : already followed live
                targets[key] = None
                continue
            port = sp.service.port
            pid = find_pid_on_port(port) if port else None
            targets[key] = self._readable_log_of(pid) if pid else None
        return targets

    @staticmethod
    def _readable_log_of(pid: int | None) -> str | None:
        """Path of a log file the pid's stdout/stderr points to."""
        if not pid:
            return None
        for fd in ("1", "2"):
            try:
                link = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            # /dev/pts/*, pipe:, socket → not tailable
            if link.startswith(("/dev/pts/", "pipe:", "socket:", "anon:")):
                continue
            if os.path.isfile(link):
                return link
        return None

    def _poll_external_logs(self):
        """Tails external services' log files (offsets persisted)."""
        targets = self._external_log_targets()
        for key, path in targets.items():
            if not path:
                continue
            state = self._log_tails.get(key)
            if not isinstance(state, tuple):
                # first attach : at most the last MAX_LOG_BACKLOG
                # bytes (potentially huge file), resuming at the
                # first complete line.
                start = 0
                try:
                    size = os.path.getsize(path)
                    start = max(0, size - MAX_LOG_BACKLOG)
                    if start:
                        with open(path, "rb") as f:
                            f.seek(start)
                            f.readline()  # drops a possibly truncated line
                            start = f.tell()
                except OSError:
                    start = 0
                state = (path, start)
            old_path, offset = state
            try:
                size = os.path.getsize(path)
                if path != old_path or size < offset:
                    offset = 0  # file rotated or changed
                if size > offset:
                    # binary read : offset = real byte offset,
                    # consistent with getsize() and the first attach's tell()
                    with open(path, "rb") as f:
                        f.seek(offset)
                        raw = f.read(size - offset)
                        offset = f.tell()
                    for line in raw.decode("utf-8", errors="replace").splitlines():
                        if line.strip():
                            self._append_log(key, line)
            except OSError:
                pass
            self._log_tails[key] = (path, offset)

    def _append_log(self, key: str, line: str):
        name = self.procs[key].service.name
        self.logs.append(f"[{name}] {line}")
        # follows the bottom of the log if the user has not scrolled
        sb = self.logs.verticalScrollBar()
        if sb.value() >= sb.maximum() - 40:
            sb.setValue(sb.maximum())

    def _copy_last_logs(self, n: int = 200):
        lines = self.logs.toPlainText().splitlines()[-n:]
        QApplication.clipboard().setText("\n".join(lines))

    def _on_state(self, key: str, state: str):
        sp = self.procs[key]
        self.status_dots[key].setPixmap(status_icon(state).pixmap(18, 18))
        lbl = getattr(sp, "_state_label", None)
        if lbl is not None:
            lbl.setText(_t("status_" + state))
            lbl.setStyleSheet(f"color: {STATUS_COLORS[state]}; font-weight: bold;")
        active = state in ("starting", "running")
        stopping = state == "stopping"
        for attr, enabled in (("_btn_start", not active),
                              ("_btn_stop", active),
                              ("_btn_restart", active)):
            btn = getattr(sp, attr, None)
            if btn is not None:
                btn.setEnabled(enabled and not stopping)

    def _start(self, key: str):
        self.procs[key].start()

    def _stop(self, key: str):
        self.procs[key].stop()

    def _restart(self, key: str):
        self.procs[key].restart()


# ------------------------------------------------------ "model" paths
#
# basalt resolves its config "model" field from the config file's folder :
# relative → joined to that folder, absolute → as-is, "~" expanded
# (serve/config.py). So we write a relative path when the models folder is
# located there (readable, movable with the repo), absolute otherwise.

def models_rel_prefix(models_dir: str, config_path: str) -> str:
    """Prefix (models folder) relative to the config file if possible,
    absolute otherwise (different volume or folder outside the repo)."""
    cfg_dir = os.path.dirname(os.path.abspath(config_path))
    mdir = os.path.abspath(models_dir)
    try:
        rel = os.path.relpath(mdir, cfg_dir)
    except ValueError:  # different volumes (Windows)
        return mdir + os.sep
    return mdir + os.sep if rel.startswith(os.pardir + os.sep) else rel + os.sep


def model_path_for(models_dir: str, config_path: str, fname: str) -> str:
    """Path to write in the basalt config "model" field for fname."""
    return os.path.join(models_rel_prefix(models_dir, config_path), fname)


def model_entry_in_dir(entry: dict, config_path: str, directory: str) -> bool:
    """True if the models[] entry points (after resolution) to `directory`."""
    mp = entry.get("model") if isinstance(entry, dict) else None
    if not isinstance(mp, str) or not mp:
        return False
    cfg_dir = os.path.dirname(os.path.abspath(config_path))
    full = os.path.normpath(os.path.join(cfg_dir, os.path.expanduser(mp)))
    target = os.path.abspath(directory)
    return full == target or full.startswith(target + os.sep)


def rewrite_config_models(config_path: str, data: dict, affected: list, new_dir: str) -> int:
    """Rewrites the `affected` entries (from data["models"]) to point at
    `new_dir`, then writes the file (auto backup). Returns the number
    modified. Raises OSError if writing fails."""
    for entry in affected:
        fname = os.path.basename(entry["model"])
        entry["model"] = model_path_for(new_dir, config_path, fname)
    config_editor.write_config(config_path, data)
    return len(affected)


class ConfigTab(QWidget):
    """Basalt Config tab : model activation + common fields + JSON editing."""

    def __init__(self, config_path: str, basalt_dir: str, parent=None):
        super().__init__(parent)
        self.config_path = config_path
        self.basalt_dir = basalt_dir
        self.models_dir = os.path.join(basalt_dir, "models")
        lay = QVBoxLayout(self)

        info = QLabel(_t("config_file", path=f"<code>{config_path}</code>"))
        info.setTextFormat(Qt.RichText)
        self.info_lbl = info
        lay.addWidget(info)

        # --- vertical split : form on the left, JSON on the right
        from PySide6.QtWidgets import QSplitter

        splitter = QSplitter(Qt.Horizontal)

        # --- left panel : models (listbox) + refresh button + form
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)

        # --- model choice : dropdown (like Server/Model/Engine)
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel(_t("available_models") + " :"))
        self.model_combo = QComboBox()
        self.model_combo.setToolTip(_t("model_listbox_tip"))
        # selecting a model -> activation in the config
        self.model_combo.currentIndexChanged.connect(self._on_model_selected)
        model_row.addWidget(self.model_combo, 1)
        btn_refresh_models = QPushButton(_t("refresh_listing"))
        btn_refresh_models.clicked.connect(self.refresh_model_list)
        model_row.addWidget(btn_refresh_models)
        ll.addLayout(model_row)

        # full form of the basalt options (UI)
        self._build_fields_form(ll)
        splitter.addWidget(left)

        # --- right panel : JSON editor + actions
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(QLabel(f"<b>{_t('json_config')}</b>"))
        self.editor = QTextEdit()
        self.editor.setLineWrapMode(QTextEdit.NoWrap)
        font = self.editor.font()
        font.setFamily("monospace")
        font.setPointSize(10)
        self.editor.setFont(font)
        rl.addWidget(self.editor, 2)

        btn_row = QHBoxLayout()
        self.btn_reload = QPushButton(_t("reload"))
        self.btn_save = QPushButton(_t("save"))
        self.btn_add_model = QPushButton(_t("add_model"))
        btn_row.addWidget(self.btn_reload)
        btn_row.addWidget(self.btn_save)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_add_model)
        rl.addLayout(btn_row)
        splitter.addWidget(right)

        splitter.setSizes([520, 460])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        lay.addWidget(splitter, 1)

        self.status = QLabel("")
        lay.addWidget(self.status)

        self.btn_reload.clicked.connect(self.reload)
        self.btn_save.clicked.connect(self.save)
        self.btn_add_model.clicked.connect(self.add_model_dialog)

        # automatic reload if the config file changes on disk
        # (we watch the folder : write_config replaces the file via
        # os.replace, which would break inode watching)
        self._last_file_data: dict = {}
        self._cfg_watcher = QFileSystemWatcher(self)
        self._cfg_watcher.directoryChanged.connect(self._on_config_dir_changed)
        self._arm_config_watcher()

        self.reload()
        self.refresh_model_list()
        self._fill_fields_from_config()

    # ------------------------------------------------- full form

    def _build_fields_form(self, parent_layout):
        """Builds the form : section selector (dropdown)
        + fixed-size scrolling area."""
        from PySide6.QtWidgets import QScrollArea

        self._widgets: dict[str, object] = {}

        sections = [
            (_t("section_server"), [f for f in config_fields.SERVER_FIELDS]),
            (_t("section_model_gpu"), [f for f in config_fields.ENGINE_FIELDS
                                      if f[4] == "entry"]),
            (_t("section_engine"), [f for f in config_fields.ENGINE_FIELDS
                                    if f[4] == "engine"]),
        ]

        # --- section selector : dropdown (fixed size)
        selector_row = QHBoxLayout()
        selector_row.addWidget(QLabel(_t("config_section") + " :"))
        self.section_combo = QComboBox()
        for title, _fields in sections:
            self.section_combo.addItem(title)
        self.section_combo.currentIndexChanged.connect(self._on_section_changed)
        selector_row.addWidget(self.section_combo, 1)
        parent_layout.addLayout(selector_row)

        # --- scrolling area : as large as possible in the panel
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(480)
        inner = QWidget()
        vlay = QVBoxLayout(inner)
        vlay.setSpacing(4)

        self._section_bodies: list[QWidget] = []
        lang = i18n.get_language()
        for title, fields in sections:
            body = QWidget()
            form = QFormLayout(body)
            form.setContentsMargins(8, 2, 8, 8)
            for key, label, typ, values, _where, desc in fields:
                # label and description translated if available
                translated = config_labels.CONFIG_LABELS.get(lang, {}).get(key)
                if translated:
                    label, desc = translated
                w = self._make_field_widget(key, label, typ, values)
                if w is not None:
                    self._widgets[key] = w
                    # tooltip : parameter description (basalt docs)
                    lbl_widget = QLabel(label + " :")
                    if desc:
                        tip = f"<b>{label}</b><br><br>{desc}"
                        lbl_widget.setToolTip(tip)
                        w.setToolTip(tip)
                    form.addRow(lbl_widget, w)
            self._section_bodies.append(body)
            vlay.addWidget(body)

        self._form_scroll = scroll
        self._form_vlay = vlay
        scroll.setWidget(inner)
        # shows the first section by default
        self._on_section_changed(0)

        # The "Apply" button stays visible at the bottom of the left
        # panel, outside the scrolling area.
        apply_row = QHBoxLayout()
        btn_apply = QPushButton(_t("apply_fields"))
        btn_apply.setToolTip(_t("apply_fields"))
        btn_apply.clicked.connect(self.apply_fields)
        apply_row.addWidget(btn_apply)
        apply_row.addStretch(1)

        parent_layout.addWidget(scroll, 0)
        parent_layout.addLayout(apply_row)

    def _on_section_changed(self, index: int):
        """Shows the section chosen in the dropdown, hides the others."""
        for i, body in enumerate(self._section_bodies):
            body.setVisible(i == index)

    def _make_field_widget(self, key: str, label: str, typ: str, values):
        """Creates the widget suited to the type ; None if unknown type."""
        if typ == "switch":
            cb = QCheckBox()
            return cb
        if typ == "int":
            sb = QSpinBox()
            sb.setRange(-1_000_000_000, 1_000_000_000)
            sb.setSpecialValueText(_t("undefined"))
            sb.setMinimum(-1_000_000_000)
            sb.setValue(sb.minimum())  # neutral : specialValueText
            return sb
        if typ == "float":
            from PySide6.QtWidgets import QDoubleSpinBox
            ds = QDoubleSpinBox()
            ds.setRange(-1000.0, 1000.0)
            ds.setDecimals(3)
            ds.setSpecialValueText(_t("undefined"))
            ds.setValue(-1000.0)  # neutral
            return ds
        if typ == "combo":
            cb = QComboBox()
            cb.setEditable(True)
            # "undefined" = empty text ; setCurrentText with an out-of-
            # list value gives index -1, which lets us distinguish
            # "neutral" (index 0, empty text) from a real value.
            cb.addItem("")
            if values:
                cb.addItems(values)
            cb.setCurrentIndex(0)
            return cb
        if typ in ("str", "strlist", "intlist"):
            le = QLineEdit()
            if typ == "strlist":
                le.setPlaceholderText(_t("comma_separated"))
            return le
        return None

    _NEUTRAL_INT = -1_000_000_000
    _NEUTRAL_FLOAT = -1000.0

    def _set_widget_value(self, key: str, value):
        """None/neutral value resets the field to 'undefined' state."""
        w = self._widgets.get(key)
        if w is None:
            return
        from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox,
                                       QLineEdit, QSpinBox)
        if isinstance(w, QCheckBox):
            w.setChecked(bool(value))
        elif isinstance(w, QSpinBox):
            try:
                v = int(value) if value is not None else self._NEUTRAL_INT
            except (TypeError, ValueError):
                v = self._NEUTRAL_INT
            w.setValue(v)
        elif isinstance(w, QDoubleSpinBox):
            try:
                v = float(value) if value is not None else self._NEUTRAL_FLOAT
            except (TypeError, ValueError):
                v = self._NEUTRAL_FLOAT
            w.setValue(v)
        elif isinstance(w, QComboBox):
            if value is None or str(value) == "":
                w.setCurrentIndex(0)
                w.setEditText("")
            else:
                w.setCurrentText(str(value))
        elif isinstance(w, QLineEdit):
            if isinstance(value, list):
                w.setText(", ".join(str(x) for x in value))
            elif value is None:
                w.clear()
            else:
                w.setText(str(value))

    def _get_widget_value(self, key: str, typ: str):
        """Entered value ; None if the field is "undefined" (do not apply)."""
        w = self._widgets.get(key)
        if w is None:
            return None
        from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox,
                                       QLineEdit, QSpinBox)
        if isinstance(w, QCheckBox):
            return True if w.isChecked() else None  # switch unchecked = key absent
        if isinstance(w, QSpinBox):
            return None if w.value() == self._NEUTRAL_INT else w.value()
        if isinstance(w, QDoubleSpinBox):
            return None if w.value() == self._NEUTRAL_FLOAT else w.value()
        if isinstance(w, QComboBox):
            txt = w.currentText().strip()
            if not txt:
                return None  # "undefined"
            return txt
        if isinstance(w, QLineEdit):
            txt = w.text().strip()
            if not txt:
                return None
            if typ == "strlist":
                return [p.strip() for p in txt.split(",") if p.strip()]
            if typ == "intlist":
                try:
                    return [int(p.strip()) for p in txt.split(",") if p.strip()]
                except ValueError:
                    return None
            return txt
        return None

    # ------------------------------------------------- model listing

    def _config_models(self) -> list[dict]:
        try:
            data = json.loads(self.editor.toPlainText())
            return data.get("models", []) or []
        except json.JSONDecodeError:
            return []

    def refresh_model_list(self):
        """Fills the combo with ALL downloaded .basalt files (disk),
        pre-selecting the active model of the config."""
        self.model_combo.blockSignals(True)
        self.model_combo.clear()

        try:
            files = sorted(
                f for f in os.listdir(self.models_dir)
                if f.lower().endswith(".basalt") and os.path.isfile(
                    os.path.join(self.models_dir, f)
                )
            )
        except OSError:
            files = []

        if not files:
            self.model_combo.addItem(_t("no_basalt_files",
                                       dir=self.models_dir))
            self.model_combo.setItemData(0, None, Qt.UserRole)
            self.model_combo.blockSignals(False)
            return

        # if the config still points at the REMPLIS-MOI placeholder (or has
        # no model) and a .basalt is available, fill it automatically
        # with the first available one
        self._autofill_model(files)

        active = {os.path.basename(m.get("model", ""))
                  for m in self._config_models()}

        active_index = 0
        for i, fname in enumerate(files):
            path = os.path.join(self.models_dir, fname)
            size_gib = os.path.getsize(path) / 2**30
            # marks the active model with an asterisk
            label = f"{fname}  ({size_gib:.1f} Go)"
            if fname in active:
                label = f"★ {label}"
                active_index = i
            self.model_combo.addItem(label)
            self.model_combo.setItemData(i, fname, Qt.UserRole)

        self.model_combo.setCurrentIndex(active_index)
        self.model_combo.blockSignals(False)

    def set_models_dir(self, d: str):
        """Changes the listed models folder (sync with ModelsTab)."""
        if os.path.abspath(d) == os.path.abspath(self.models_dir):
            return
        self.models_dir = d
        self.refresh_model_list()

    def _models_rel_prefix(self) -> str:
        """Path prefix of the models folder (see models_rel_prefix)."""
        return models_rel_prefix(self.models_dir, self.config_path)

    def _model_rel_path(self, fname: str) -> str:
        """Path to write in the config "model" field for fname."""
        return model_path_for(self.models_dir, self.config_path, fname)

    def _autofill_model(self, files: list) -> None:
        """Automatically fills the REMPLIS-MOI placeholder with the
        first available model (without user intervention)."""
        if not files:
            return
        try:
            data = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError:
            return
        models = data.get("models") or []
        cur = (models[0].get("model", "")
               if models and isinstance(models[0], dict) else "")
        if cur and "REMPLIS-MOI" not in cur:
            return  # a real model is already active : leave it alone
        rel = self._model_rel_path(files[0])
        if models and isinstance(models[0], dict):
            models[0]["model"] = rel
        else:
            data["models"] = [{"model": rel}]
        self.editor.setPlainText(json.dumps(data, indent=2, ensure_ascii=False))
        try:
            config_editor.write_config(self.config_path, data)
            self._last_file_data = data
        except OSError:
            pass

    def _on_model_selected(self, index: int):
        """Selection of a model in the combo : activates it in the config.

        Only the "model" path of the existing entry is replaced : all
        other settings (context, reasoning budget, keys…) are kept as
        they are - no default config is re-applied. A minimal entry
        (path only) is created only if the config has none.
        """
        if index < 0:
            return
        fname = self.model_combo.itemData(index, Qt.UserRole)
        if not fname:
            return
        rel_path = self._model_rel_path(fname)

        try:
            data = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError:
            self.status.setText(_t("fix_json_first"))
            self.status.setStyleSheet(f"color: {COLOR_RED};")
            return

        models = data.setdefault("models", [])
        if models and isinstance(models[0], dict):
            # model change : only the path moves, the rest of the
            # existing entry is kept (no default config)
            models[0]["model"] = rel_path
        else:
            models[:] = [{"model": rel_path}]
        self.editor.setPlainText(json.dumps(data, indent=2, ensure_ascii=False))
        self.refresh_model_list()  # resyncs the ★ of the active model

        # immediate file write (same mechanic as the Save button :
        # prior .bak backup, atomic write)
        try:
            config_editor.write_config(self.config_path, data)
            self._last_file_data = data
            self._set_status(_t("model_activated", name=fname), COLOR_GREEN)
        except Exception as e:  # noqa: BLE001
            self._set_status(_t("write_error", err=e), COLOR_RED)

    # ------------------------------------------------------ champs UI

    def _fill_fields_from_config(self):
        """Pre-fills all form fields from the loaded JSON."""
        try:
            data = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError:
            return
        server = data.get("server", {}) or {}
        engine = data.get("engine", {}) or {}
        models = data.get("models", []) or []
        m0 = models[0] if models else {}
        for key, _label, typ, _values, where, _desc in config_fields.ALL_FIELDS:
            # basalt inherits in both directions : an 'engine' field can be
            # carried by the model entry and vice versa. We look in the
            # declared section, then in the other (entry ↔ engine).
            primary = {"server": server, "engine": engine, "entry": m0}[where]
            if key in primary:
                source = primary
            else:
                other = m0 if where != "entry" else engine
                source = other if key in other else primary
            if key in source:
                self._set_widget_value(key, source[key])
            else:
                # field not set : reset (switch unchecked, empty text…)
                self._set_widget_value(key, None)

    def apply_fields(self):
        """Reports all form fields back into the displayed JSON."""
        try:
            data = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError as e:
            self._set_status(f"JSON invalide : {e}", COLOR_RED)
            return
        server = data.setdefault("server", {})
        engine = data.setdefault("engine", {})
        models = data.get("models", []) or []
        m0 = models[0] if models else None

        applied = 0
        for key, label, typ, values, where, _desc in config_fields.ALL_FIELDS:
            val = self._get_widget_value(key, typ)
            target = {"server": server, "engine": engine, "entry": m0}[where]
            if target is None:
                continue  # no model : 'entry' fields are ignored

            # where does the key currently live ? (declared section first,
            # then the other - basalt entry ↔ engine inheritance)
            sections = []
            if key in target:
                sections.append(target)
            other = m0 if where != "entry" else engine
            if key in other:
                sections.append(other)

            if val is None:
                # "undefined" field : if the key exists somewhere,
                # the user unchecked/emptied it -> remove it.
                for sec in sections:
                    if key in sec:
                        del sec[key]
                        applied += 1
                continue

            if not sections:
                target[key] = val  # new key : declared section
                applied += 1
                continue
            # existing key : write in the section where it lives
            # (the first found), without duplicating.
            for sec in sections:
                if sec[key] != val:
                    sec[key] = val
                    applied += 1
                    break
        self.editor.setPlainText(json.dumps(data, indent=2, ensure_ascii=False))

        if applied == 0:
            # nothing to report : the JSON already matches the form
            # fields (typical case : only the model changed via the
            # dropdown - already saved). No useless write.
            self._set_status(_t("fields_no_change"), COLOR_ORANGE)
            return

        # immediate file write (same mechanic as the Save button :
        # prior .bak backup, atomic write)
        try:
            config_editor.write_config(self.config_path, data)
            self._last_file_data = data
            self._set_status(_t("fields_applied", n=applied), COLOR_GREEN)
        except Exception as e:  # noqa: BLE001
            self._set_status(_t("write_error", err=e), COLOR_RED)

    # ------------------------------------------------------ reload / save

    def reload(self):
        try:
            data = config_editor.read_config(self.config_path)
            self.editor.setPlainText(json.dumps(data, indent=2, ensure_ascii=False))
            self._last_file_data = data
            self._set_status(_t("config_loaded"), COLOR_GREEN)
            self._fill_fields_from_config()
        except Exception as e:  # noqa: BLE001
            self._set_status(_t("read_error", err=e), COLOR_RED)

    def save(self):
        text = self.editor.toPlainText()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            self._set_status(f"JSON invalide : {e}", COLOR_RED)
            return
        try:
            config_editor.write_config(self.config_path, data)
            self._last_file_data = data
            self._set_status(_t("config_saved"), COLOR_GREEN)
        except Exception as e:  # noqa: BLE001
            self._set_status(_t("write_error", err=e), COLOR_RED)

    # --------------------------------------- automatic file reload
    def _arm_config_watcher(self):
        """Watches the config file's folder (not the file : it is
        replaced by os.replace, which would invalidate inode watching)."""
        self._cfg_watcher.removePaths(self._cfg_watcher.directories())
        d = os.path.dirname(self.config_path)
        if d and os.path.isdir(d):
            self._cfg_watcher.addPath(d)

    def _on_config_dir_changed(self, _dir: str):
        if not os.path.isfile(self.config_path):
            return  # deleted/moved : leave the editor alone
        try:
            data = config_editor.read_config(self.config_path)
        except (OSError, json.JSONDecodeError):
            return  # unreadable or write in progress : wait for the next event
        if data == self._last_file_data:
            return  # another file of the folder changed (.bak, .tmp…)

        new_text = json.dumps(data, indent=2, ensure_ascii=False)
        try:
            current = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError:
            current = None
        if current == data:
            self._last_file_data = data  # e.g. our own backup
            return
        if current is not None and current != self._last_file_data:
            # unsaved modifications in the editor : do not overwrite them
            self._last_file_data = data
            self._set_status(_t("config_ext_changed_dirty"), COLOR_ORANGE)
            return
        # editor aligned with the old file : automatic reload
        self.editor.setPlainText(new_text)
        self._fill_fields_from_config()
        self.refresh_model_list()  # resyncs the ★ of the active model
        self._last_file_data = data
        self._set_status(_t("config_reloaded"), COLOR_GREEN)

    def set_config_path(self, path: str):
        """Switches to another config file (Settings) : watcher + reload."""
        if os.path.abspath(path) == os.path.abspath(self.config_path):
            return
        self.config_path = path
        self.info_lbl.setText(_t("config_file", path=f"<code>{path}</code>"))
        self._arm_config_watcher()
        self.reload()
        self.refresh_model_list()

    def _set_status(self, text: str, color: str):
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color};")

    def add_model_dialog(self):
        model_path, ok = QInputDialog.getText(
            self, _t("add_model_title"), _t("model_path_label"),
            text=self._models_rel_prefix(),
        )
        if not ok or not model_path.strip():
            return
        gpu, ok = QInputDialog.getText(self, _t("gpu_label"), _t("gpu_label"), text="0")
        if not ok:
            return
        ctx, ok = QInputDialog.getInt(self, _t("ctx_label"), _t("ctx_label"),
                                      262144, 1024, 10_000_000)
        if not ok:
            return
        kv, ok = QInputDialog.getItem(self, "KV", "KV :",
                                      ["int8", "q8_0", "f16"], 0, False)
        if not ok:
            return
        ple, ok = QInputDialog.getItem(self, "ple-io", "ple-io :",
                                       ["ram", "disk"], 0, False)
        if not ok:
            return
        vis, ok = QInputDialog.getItem(self, "vision", "vision :",
                                       ["dynamic", "on", "off"], 0, False)
        if not ok:
            return

        try:
            data = json.loads(self.editor.toPlainText())
        except json.JSONDecodeError:
            QMessageBox.warning(self, _t("tab_config"), _t("fix_json_first"))
            return
        models = data.setdefault("models", [])
        entry = {
            "model": model_path.strip(),
            "fit-max-tokens": True,
            "gpu": gpu.strip() or "0",
            "max-context": int(ctx),
            "kv": kv,
            "ple-io": ple,
            "vision": vis,
        }
        models.append(entry)
        self.editor.setPlainText(json.dumps(data, indent=2, ensure_ascii=False))
        self.refresh_model_list()

        # immediate file write (same mechanic as the Save button :
        # prior .bak backup, atomic write)
        try:
            config_editor.write_config(self.config_path, data)
            self._last_file_data = data
            self._set_status(_t("model_added"), COLOR_GREEN)
        except Exception as e:  # noqa: BLE001
            self._set_status(_t("write_error", err=e), COLOR_RED)


class ModelsTab(QWidget):
    """HF Models tab : search, download, local listing, deletion."""

    local_changed = Signal()  # emitted after a download or a deletion
    models_dir_changed = Signal(str)  # emitted when the user picks a folder
    basalt_config_updated = Signal()  # emitted when the basalt config is rewritten

    def __init__(self, basalt_dir: str, app_cfg: appconfig.AppConfig,
                 config_path: str = "", parent=None):
        super().__init__(parent)
        self.basalt_dir = basalt_dir
        self.app_cfg = app_cfg
        self.config_path = config_path or os.path.join(basalt_dir, "basalt_config.json")
        self.models_dir = app_cfg.models_dir_resolved(basalt_dir)
        self.cache_dir = os.path.join(basalt_dir, ".hf-cache")  # dedicated HF_HOME
        self.token_file = os.path.join(basalt_dir, ".hf-token")  # persisted token (600)
        self.results: list[dict] = []
        self._worker: HfSearchWorker | None = None
        self._dl_worker: DownloadWorker | None = None

        lay = QVBoxLayout(self)

        # --- search bar
        search_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(_t("search_placeholder"))
        self.search_edit.returnPressed.connect(self.search)
        btn_search = QPushButton(_t("search"))
        btn_search.clicked.connect(self.search)
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(btn_search)
        # search result limit (persisted in the app config)
        search_row.addWidget(QLabel(_t("search_limit")))
        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(10, 500)
        self.limit_spin.setValue(int(app_cfg.hf_search_limit))
        self.limit_spin.setToolTip(_t("search_limit_tip"))
        self.limit_spin.valueChanged.connect(
            lambda v: setattr(app_cfg, "hf_search_limit", v) or app_cfg.save())
        search_row.addWidget(self.limit_spin)
        lay.addLayout(search_row)

        note = QLabel(_t("basalt_only_note"))
        note.setTextFormat(Qt.RichText)
        note.setStyleSheet("color: #666;")
        lay.addWidget(note)

        # --- HF results table
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [_t("col_repo"), _t("col_size"), _t("col_downloads"),
             _t("col_likes"), _t("col_updated"), _t("col_actions")]
        )
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for c in (1, 2, 3, 4):
            self.table.horizontalHeader().setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        lay.addWidget(self.table, 2)

        # --- models folder (download + local listing)
        dir_row = QHBoxLayout()
        dir_lbl_title = QLabel(_t("models_dir_label"))
        dir_row.addWidget(dir_lbl_title)
        self.dir_lbl = QLabel(self.models_dir)
        self.dir_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.dir_lbl.setToolTip(_t("models_dir_tip"))
        self.dir_lbl.setStyleSheet("color: #444;")
        dir_row.addWidget(self.dir_lbl, 1)
        btn_pick_dir = QPushButton(_t("models_dir_pick"))
        btn_pick_dir.setToolTip(_t("models_dir_pick_tip"))
        btn_pick_dir.clicked.connect(self.pick_dir)
        dir_row.addWidget(btn_pick_dir)
        lay.addLayout(dir_row)

        # --- models already downloaded locally
        lay.addWidget(QLabel(f"<b>{_t('downloaded_models')}</b>"))
        self.local_table = QTableWidget(0, 3)
        self.local_table.setHorizontalHeaderLabels(
            [_t("col_file"), _t("col_size_short"), _t("col_actions")]
        )
        self.local_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.local_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.local_table.verticalHeader().setVisible(False)
        self.local_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.local_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.local_table.setMaximumHeight(140)
        lay.addWidget(self.local_table)

        # --- HF token (rate/limits)
        token_row = QHBoxLayout()
        token_row.addWidget(QLabel(_t("hf_token")))
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.Password)
        self.token_edit.setPlaceholderText(_t("hf_token_placeholder"))
        self.btn_show_token = QPushButton("👁")
        self.btn_show_token.setCheckable(True)
        self.btn_show_token.setFixedWidth(36)
        self.btn_show_token.setToolTip(_t("show_token"))
        self.btn_show_token.toggled.connect(
            lambda on: self.token_edit.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password
            )
        )
        btn_save_token = QPushButton("💾")
        btn_save_token.setFixedWidth(36)
        btn_save_token.setToolTip(_t("save_token"))
        btn_save_token.clicked.connect(self.save_token)
        token_row.addWidget(self.token_edit, 1)
        token_row.addWidget(self.btn_show_token)
        token_row.addWidget(btn_save_token)
        lay.addLayout(token_row)
        self._load_token()

        # --- progress + log
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)
        self.progress_lbl = QLabel("")
        self.progress_lbl.setVisible(False)
        lay.addWidget(self.progress_lbl)

        btn_cancel = QPushButton(_t("cancel_download"))
        btn_cancel.setVisible(False)
        btn_cancel.clicked.connect(self.cancel_download)
        lay.addWidget(btn_cancel, 0, Qt.AlignRight)
        self.btn_cancel = btn_cancel
        self._dl_cancelled = False

        self.dl_log = QTextEdit()
        self.dl_log.setReadOnly(True)
        self.dl_log.setMaximumHeight(140)
        self.dl_log.setVisible(False)
        lay.addWidget(self.dl_log)

        self.status = QLabel("")
        lay.addWidget(self.status)

        self.refresh_local()

    # ------------------------------------------------------ token HF

    def _load_token(self):
        """Pre-fills the field : local file first, else HF_TOKEN from env."""
        token = ""
        try:
            with open(self.token_file, "r", encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            token = os.environ.get("HF_TOKEN", "")
        if token:
            self.token_edit.setText(token)

    def save_token(self):
        token = self.token_edit.text().strip()
        try:
            if token:
                with open(self.token_file, "w", encoding="utf-8") as f:
                    f.write(token)
                os.chmod(self.token_file, 0o600)
                self._set_status(_t("token_saved"), COLOR_GREEN)
            else:
                if os.path.exists(self.token_file):
                    os.remove(self.token_file)
                self.token_edit.clear()
                self._set_status(_t("token_removed"), COLOR_ORANGE)
        except OSError as e:
            self._set_status(_t("search_error", err=e), COLOR_RED)

    # ------------------------------------------------------ local

    def set_models_dir(self, d: str):
        """Changes the listed models folder (sync with ConfigTab)."""
        if os.path.abspath(d) == os.path.abspath(self.models_dir):
            return
        self.models_dir = d
        self.refresh_local()

    def refresh_local(self):
        try:
            files = sorted(
                f for f in os.listdir(self.models_dir)
                if f.lower().endswith(".basalt") and os.path.isfile(
                    os.path.join(self.models_dir, f)
                )
            )
        except OSError:
            files = []
        self.local_table.setRowCount(len(files))
        for row, fname in enumerate(files):
            size = os.path.getsize(os.path.join(self.models_dir, fname))
            self.local_table.setItem(row, 0, QTableWidgetItem(fname))
            self.local_table.setItem(row, 1, QTableWidgetItem(_fmt_bytes(size)))
            btn_del = QPushButton(_t("delete"))
            btn_del.setToolTip(_t("delete"))
            btn_del.clicked.connect(lambda _, f=fname: self.delete_local(f))
            self.local_table.setCellWidget(row, 2, btn_del)

    def delete_local(self, fname: str):
        path = os.path.join(self.models_dir, fname)
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(_t("delete_model_title"))
        box.setText(_t("delete_model_confirm", name=fname, size=_fmt_bytes(size)))
        box.setInformativeText(_t("delete_model_info"))
        btn_delete = box.addButton(_t("btn_delete_file"), QMessageBox.DestructiveRole)
        btn_cancel = box.addButton(_t("cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(btn_cancel)  # Cancel by default (safety)
        box.exec()
        if box.clickedButton() is not btn_delete:
            return
        try:
            os.remove(path)
            self._set_status(_t("deleted", name=fname), COLOR_ORANGE)
            self.local_changed.emit()
        except OSError as e:
            self._set_status(_t("search_error", err=e), COLOR_RED)
        self.refresh_local()

    # ------------------------------------------------------ HF search

    def pick_dir(self):
        d = _choose_dir(self, _t("choose_dir"), self.models_dir)
        if not d:
            return
        old = self.models_dir
        if os.path.abspath(d) == os.path.abspath(old):
            return
        # before switching : offer to move the models already there, then
        # rewrite the basalt config so it targets the new folder
        self._offer_move_models(old, d)
        self._offer_config_update(old, d)
        self.set_models_dir(d)
        self.app_cfg.models_dir = d
        try:
            self.app_cfg.save()  # persisted for next launches
        except OSError:
            pass  # the session works anyway with the chosen folder

    def _local_basalt_files(self, directory: str) -> list[str]:
        try:
            return sorted(
                f for f in os.listdir(directory)
                if f.lower().endswith(".basalt")
                and os.path.isfile(os.path.join(directory, f))
            )
        except OSError:
            return []

    def _offer_move_models(self, old_dir: str, new_dir: str):
        """Offers to move the .basalt files from the old to the new folder."""
        files = self._local_basalt_files(old_dir)
        if not files:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(_t("move_models_title"))
        box.setText(_t("move_models_question", n=len(files)))
        box.setInformativeText(
            _t("move_models_info", dir=new_dir, files="\n".join(files)))
        btn_move = box.addButton(_t("move_models_btn"), QMessageBox.AcceptRole)
        box.addButton(_t("cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(btn_move)
        box.exec()
        if box.clickedButton() is not btn_move:
            return
        # synchronous move : instant on the same filesystem (rename),
        # synchronized copy (wait cursor) otherwise
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            moved, skipped, failed = self._move_basalt_files(old_dir, new_dir, files)
        finally:
            QApplication.restoreOverrideCursor()
        parts = [_t("models_moved", n=len(moved))]
        if skipped:
            parts.append(_t("models_move_skipped", n=len(skipped)))
        if failed:
            parts.append(_t("models_move_failed", n=len(failed)))
        color = COLOR_GREEN if not failed else COLOR_ORANGE
        self._set_status(" · ".join(parts), color)

    @staticmethod
    def _move_basalt_files(old_dir: str, new_dir: str, files: list[str]):
        """Moves the .basalt files from old_dir to new_dir without ever
        overwriting. Returns (moved, skipped, failed) - failed = [(name, error), …]."""
        moved, skipped, failed = [], [], []
        try:
            os.makedirs(new_dir, exist_ok=True)
        except OSError as e:
            return [], [], [("*", str(e))]
        for fname in files:
            dst = os.path.join(new_dir, fname)
            if os.path.exists(dst):
                skipped.append(fname)  # never overwrite an existing one
                continue
            try:
                shutil.move(os.path.join(old_dir, fname), dst)
                moved.append(fname)
            except (OSError, shutil.Error) as e:
                failed.append((fname, str(e)))
        return moved, skipped, failed

    def _offer_config_update(self, old_dir: str, new_dir: str):
        """Offers to rewrite the models[] entries targeting old_dir."""
        if not self.config_path or not os.path.isfile(self.config_path):
            return
        try:
            data = config_editor.read_config(self.config_path)
        except (OSError, json.JSONDecodeError):
            return
        models = data.get("models") or []
        affected = [e for e in models if model_entry_in_dir(e, self.config_path, old_dir)]
        if not affected:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(_t("update_cfg_title"))
        box.setText(_t("update_cfg_question"))
        box.setInformativeText(
            _t("update_cfg_info", n=len(affected), dir=new_dir))
        btn_upd = box.addButton(_t("update_cfg_btn"), QMessageBox.AcceptRole)
        box.addButton(_t("cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(btn_upd)
        box.exec()
        if box.clickedButton() is not btn_upd:
            return
        try:
            n = rewrite_config_models(self.config_path, data, affected, new_dir)
        except OSError as e:
            self._set_status(_t("update_cfg_err", err=e), COLOR_RED)
            return
        self._set_status(_t("update_cfg_done", n=n), COLOR_GREEN)
        self.basalt_config_updated.emit()  # the Config tab reloads its JSON

    def set_models_dir(self, d: str):
        """Applies a new folder : local listing + Config notification."""
        if os.path.abspath(d) == os.path.abspath(self.models_dir):
            return
        self.models_dir = d
        self.dir_lbl.setText(d)
        self.dir_lbl.setToolTip(_t("models_dir_tip"))
        self.refresh_local()
        self.models_dir_changed.emit(d)
        self._set_status(_t("models_dir_set", dir=d), COLOR_GREEN)

    @Slot(str)
    def search(self, _=None):
        query = self.search_edit.text().strip()
        self._set_status(_t("searching"), "")
        self.table.setRowCount(0)
        self._worker = HfSearchWorker(query, self.limit_spin.value(), self)
        self._worker.finished_ok.connect(self._on_results)
        self._worker.finished_err.connect(self._on_search_err)
        self._worker.start()

    def _on_search_err(self, msg: str):
        self._set_status(_t("search_error", err=msg), COLOR_RED)

    def _on_results(self, results: list[dict]):
        self.results = results
        self.table.setRowCount(len(results))
        for row, m in enumerate(results):
            self.table.setItem(row, 0, QTableWidgetItem(m["id"]))
            sizes = m.get("sizes")
            size_color = None
            if not sizes:
                size_txt, size_tip = "-", _t("size_unknown")
                size_color = COLOR_GREY
            elif len(sizes) == 1:
                name, size = sizes[0]
                size_txt = _fmt_bytes(size) if size else "-"
                size_tip = name
            else:
                # several versions : colored indicator + detail on hover
                size_txt = f"{len(sizes)} versions"
                size_tip = "\n".join(
                    f"{n} : {_fmt_bytes(s) if s else '-'}" for n, s in sizes
                )
                size_color = COLOR_ORANGE
            size_item = QTableWidgetItem(size_txt)
            size_item.setToolTip(size_tip)
            if size_color:
                size_item.setForeground(QBrush(QColor(size_color)))
            self.table.setItem(row, 1, size_item)
            self.table.setItem(row, 2, QTableWidgetItem(f"{m['downloads']:,}"))
            self.table.setItem(row, 3, QTableWidgetItem(str(m["likes"])))
            updated = (m.get("updated") or "")[:10]
            self.table.setItem(row, 4, QTableWidgetItem(updated))

            btn = QPushButton(_t("download"))
            btn.clicked.connect(lambda _, i=row: self.download_row(i))
            self.table.setCellWidget(row, 5, btn)

        self._set_status(f"{len(results)} modèle(s) basalt trouvé(s).", COLOR_GREEN)

    # ------------------------------------------------------ download

    def download_row(self, index: int):
        if index >= len(self.results):
            return
        if self._dl_worker and self._dl_worker._proc is not None \
                and self._dl_worker._proc.state() != 0:
            QMessageBox.warning(self, _t("downloading", repo=""),
                                _t("dl_already_running"))
            return
        m = self.results[index]
        repo_id = m["id"]

        files = huggingface.list_basalt_files(repo_id)
        if files:
            # labels with size : "File.basalt  (32.0 GB)"
            labels = [
                f"{name}  ({_fmt_bytes(size)})" if size else name
                for name, size in files
            ]
            item, ok = QInputDialog.getItem(
                self, _t("dl_file_title"),
                _t("dl_file_prompt", repo=repo_id),
                labels, 0, False,
            )
            if not ok:
                return
            filename = item.rsplit("  (", 1)[0]
        else:
            filename = None

        self.dl_log.clear()
        self.dl_log.setVisible(True)
        self.progress.setVisible(True)
        self.progress_lbl.setVisible(True)
        self.btn_cancel.setVisible(True)
        self._dl_cancelled = False
        self.btn_cancel.setText(_t("cancel_download"))
        self.progress.setValue(0)
        self.progress_lbl.setText(_t("downloading", repo=repo_id))
        self._set_status(_t("downloading", repo=repo_id), "")

        self._dl_worker = DownloadWorker(
            repo_id, filename, self.models_dir, self.cache_dir,
            hf_token=self.token_edit.text().strip()
            or os.environ.get("HF_TOKEN") or None,
            parent=self,
        )
        self._dl_worker.progress.connect(self._on_progress)
        self._dl_worker.output_line.connect(self.dl_log.append)
        self._dl_worker.finished_ok.connect(self._on_dl_ok)
        self._dl_worker.finished_err.connect(self._on_dl_err)

        err = self._dl_worker.start()
        if err:
            self._on_dl_err(err)

    def cancel_download(self):
        if self._dl_cancelled:
            # 2nd click : closes the download tracking panel
            self._dl_cancelled = False
            self.dl_log.setVisible(False)
            self.progress.setVisible(False)
            self.progress_lbl.setVisible(False)
            self.btn_cancel.setVisible(False)
            self.btn_cancel.setText(_t("cancel_download"))
            self._set_status("", "")
            return
        if self._dl_worker:
            self._dl_worker.cancel()
            self._dl_cancelled = True
            self.btn_cancel.setText(_t("dl_close_window"))

    def _on_progress(self, prog):
        if prog.percent is not None:
            self.progress.setValue(int(prog.percent * 10))
        self.progress_lbl.setText(prog.format_line())

    def _on_dl_ok(self, path: str):
        self.progress.setVisible(False)
        self.progress_lbl.setVisible(False)
        self.btn_cancel.setVisible(False)
        self._set_status(f"✅ Téléchargement terminé : {path}", COLOR_GREEN)
        self.refresh_local()
        self.local_changed.emit()

    def _on_dl_err(self, msg: str):
        self.progress.setVisible(False)
        self.progress_lbl.setVisible(False)
        self.btn_cancel.setVisible(False)
        self._set_status(f"❌ {msg}", COLOR_RED)

    def _set_status(self, text: str, color: str):
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color};" if color else "")


class MonitorTab(QWidget):
    """Monitor tab : process/port/CPU/RAM/VRAM every 2 s + port alerts."""

    def __init__(self, procs: dict, monitor: Monitor, config_path: str, parent=None):
        super().__init__(parent)
        self.procs = procs
        self.monitor = monitor
        self.config_path = config_path
        self._prev_cpu: dict = {}
        lay = QVBoxLayout(self)

        self.alert_lbl = QLabel("")
        self.alert_lbl.setWordWrap(True)
        self.alert_lbl.setVisible(False)
        self.alert_lbl.setStyleSheet(
            f"color: white; background: {COLOR_RED}; padding: 6px; border-radius: 4px;"
        )
        lay.addWidget(self.alert_lbl)

        self.cards: dict[str, QLabel] = {}
        grid = QFormLayout()
        for key, sp in procs.items():
            lbl = QLabel("-")
            lbl.setTextFormat(Qt.RichText)
            lbl.setWordWrap(True)
            grid.addRow(f"<b>{sp.service.name}</b> :", lbl)
            self.cards[key] = lbl
        lay.addLayout(grid)

        self.sys_lbl = QLabel("")
        self.sys_lbl.setTextFormat(Qt.RichText)
        self.sys_lbl.setWordWrap(True)
        lay.addWidget(self.sys_lbl)

        lay.addWidget(QLabel(f"<b>{_t('api_basalt')}</b>"))
        self.api_lbl = QLabel("-")
        self.api_lbl.setTextFormat(Qt.RichText)
        self.api_lbl.setWordWrap(True)
        lay.addWidget(self.api_lbl)

        btn_row = QHBoxLayout()
        self.btn_open_basalt = QPushButton(_t("open_api"))
        btn_row.addWidget(self.btn_open_basalt)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)
        self.btn_open_basalt.clicked.connect(lambda: _open_url(self._basalt_url()))

        lay.addStretch(1)

    def _basalt_url(self) -> str:
        try:
            cfg = config_editor.read_config(self.config_path)
            return config_editor.get_server_url(cfg)
        except Exception:  # noqa: BLE001
            return "http://127.0.0.1:8081"

    def refresh(self):
        results = self.monitor.check_all()
        alerts = []
        for key, sp in self.procs.items():
            r = results.get(key, {})
            port = sp.service.port
            proc_state = sp.state
            online = r.get("online", False)

            # alert : port occupied by an unexpected process
            if port:
                occupant = port_occupant(port)
                expected = (proc_state == "running")
                if occupant and not expected and sp.state == "stopped":
                    alerts.append(
                        _t("port_occupied", port=port, proc=occupant,
                           name=sp.service.name)
                    )

            # process stats (port PID + descendants)
            stats_txt = ""
            pid = find_pid_on_port(port) if port else None
            if pid:
                st = systemstats.process_stats(pid, self._prev_cpu)
                cpu = st["cpu_pct"]
                stats_txt = _t("proc_stats", pid=pid, cpu=f"{cpu:.0f}",
                               ram=f"{st['rss_mib'] / 1024:.1f} Go")

            lat = r.get("latency_ms")
            if online:
                lat_s = f"{lat:.0f} ms" if lat is not None else "-"
                color = COLOR_GREEN
                txt = _t("online", lat=lat_s) + stats_txt
            elif proc_state in ("running", "starting"):
                txt = _t("starting_port")
                color = COLOR_ORANGE
            else:
                txt = _t("offline") + stats_txt
                color = COLOR_GREY
            self.cards[key].setText(txt)
            self.cards[key].setStyleSheet(f"color: {color};")

        # machine : RAM + GPU
        mem = systemstats.meminfo()
        gpu = systemstats.nvidia_smi_stats()
        parts = [
            _t("ram_label", used=f"{mem['used_mib'] / 1024:.1f}",
               total=f"{mem['total_mib'] / 1024:.0f}")
        ]
        if gpu:
            g = gpu["gpus"]
            if len(g) == 1:
                parts.append(
                    _t("gpu_label_fmt", used=f"{gpu['used_mib']:.0f}",
                       total=f"{gpu['total_mib']:.0f}",
                       util=f"{gpu['util_pct']:.0f}")
                )
            else:
                for i, ggpu in enumerate(g):
                    parts.append(
                        _t("gpu_i_label", i=i, used=f"{ggpu['used_mib']:.0f}",
                           total=f"{ggpu['total_mib']:.0f}",
                           util=f"{ggpu['util_pct']:.0f}")
                    )
        self.sys_lbl.setText("　·　".join(parts))
        self.sys_lbl.setStyleSheet(f"color: {COLOR_GREY};")

        # port alerts
        if alerts:
            self.alert_lbl.setText("<br>".join(alerts))
            self.alert_lbl.setVisible(True)
        else:
            self.alert_lbl.setVisible(False)

        # basalt API
        url = self._basalt_url()
        info = config_editor.check_api(url)
        if info.get("ok"):
            models = ", ".join(info.get("models", [])) or _t("no_models_listed")
            self.api_lbl.setText(_t("api_ok", url=url, models=models))
            self.api_lbl.setStyleSheet(f"color: {COLOR_GREEN};")
        else:
            self.api_lbl.setText(_t("api_fail", url=url))
            self.api_lbl.setStyleSheet(f"color: {COLOR_RED};")


def _open_url(url: str):
    import subprocess
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ window

class SettingsTab(QWidget):
    """Settings tab : configuration of Basalt-O-Matic itself."""

    settings_changed = Signal()  # emitted after an "Apply"
    language_changed = Signal()  # emitted after a language change
    restart_requested = Signal(bool)  # True = also restart basalt

    def __init__(self, app_cfg: appconfig.AppConfig, procs: dict, parent=None):
        super().__init__(parent)
        self.app_cfg = app_cfg
        self.procs = procs
        self._widgets: dict = {}  # (service, key) -> widget
        lay = QVBoxLayout(self)

        info = QLabel(_t("settings_file", path=f"<code>{appconfig.CONFIG_PATH}</code>"))
        info.setTextFormat(Qt.RichText)
        info.setTextFormat(Qt.RichText)
        lay.addWidget(info)

        # --- basalt service path
        for title, paths, defaults, svc_key in (
            (_t("basalt_section"), app_cfg.basalt, app_cfg.basalt_defaults(), "basalt"),
        ):
            frame = QFrame()
            frame.setFrameShape(QFrame.StyledPanel)
            ff = QFormLayout(frame)
            ff.addRow(f"<b>{title}</b> :", QLabel(""))

            widgets = {}

            def add_row(label, key, placeholder, is_file=False, is_dir=False):
                le = QLineEdit(getattr(paths, key) if not is_file else "")
                le.setReadOnly(True)
                if is_file:
                    le.setText(getattr(paths, key))
                le.setPlaceholderText(placeholder)
                row = QHBoxLayout()
                row.addWidget(le, 1)
                btn = QPushButton("…")
                btn.setFixedWidth(36)

                def pick(_=False, le=le, is_dir=is_dir):
                    if is_dir:
                        d = _choose_dir(self, label, le.text()
                                        or os.path.expanduser("~"))
                    else:
                        d, _ok = QFileDialog.getOpenFileName(self, label, le.text()
                                                             or os.path.expanduser("~"))
                    if d:
                        le.setText(d)

                btn.clicked.connect(pick)
                row.addWidget(btn)
                w = QWidget()
                w.setLayout(row)
                ff.addRow(label + " :", w)
                widgets[key] = le
                self._widgets[(svc_key, key)] = le

            add_row(_t("executable"), "binary", defaults["binary"])
            add_row(_t("config_file_label"), "config_file", defaults["config_file"], is_file=True)
            port = QSpinBox()
            port.setRange(0, 65535)
            port.setValue(paths.port)
            port.setSpecialValueText(_t("default"))
            ff.addRow(_t("port") + " :", port)
            widgets["port"] = port
            self._widgets[(svc_key, "port")] = port

            extra = QLineEdit(" ".join(paths.extra_args))
            extra.setPlaceholderText(_t("extra_args_placeholder"))
            ff.addRow(_t("extra_args") + " :", extra)
            widgets["extra_args"] = extra
            self._widgets[(svc_key, "extra_args")] = extra

            lay.addWidget(frame)

        # --- basalt update (release archive)
        upd_frame = QFrame()
        upd_frame.setFrameShape(QFrame.StyledPanel)
        uf = QVBoxLayout(upd_frame)
        uf.addWidget(QLabel(f"<b>{_t('update_section')}</b>"))

        self.upd_version = QLabel(_t("update_version_unknown"))
        self.upd_version.setTextFormat(Qt.RichText)
        uf.addWidget(self.upd_version)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel(_t("update_url_label")))
        self.update_url_edit = QLineEdit(app_cfg.update_url)
        self.update_url_edit.setToolTip(_t("update_url_tip"))
        url_row.addWidget(self.update_url_edit, 1)
        uf.addLayout(url_row)

        upd_btns = QHBoxLayout()
        self.upd_check_btn = QPushButton(_t("update_check"))
        self.upd_check_btn.setToolTip(_t("update_check_tip"))
        self.upd_apply_btn = QPushButton(_t("update_apply"))
        self.upd_apply_btn.setToolTip(_t("update_apply_tip"))
        self.upd_apply_btn.setEnabled(False)
        self.upd_cancel_btn = QPushButton(_t("update_cancel"))
        self.upd_cancel_btn.setVisible(False)
        upd_btns.addWidget(self.upd_check_btn)
        upd_btns.addWidget(self.upd_apply_btn)
        upd_btns.addWidget(self.upd_cancel_btn)
        upd_btns.addStretch(1)
        uf.addLayout(upd_btns)

        self.upd_log = QTextEdit()
        self.upd_log.setReadOnly(True)
        upd_font = self.upd_log.font()
        upd_font.setFamily("monospace")
        upd_font.setPointSize(9)
        self.upd_log.setFont(upd_font)
        self.upd_log.setMaximumHeight(140)
        self.upd_log.setVisible(False)
        uf.addWidget(self.upd_log)

        self.upd_status = QLabel("")
        uf.addWidget(self.upd_status)
        lay.addWidget(upd_frame)

        self._restart_after_update = False
        self._updater = BasaltUpdater(self._basalt_dir(),
                                      repo_url=app_cfg.update_url,
                                      parent=self)
        self._updater.info.connect(self._on_update_info)
        self._updater.output_line.connect(self._on_update_line)
        self._updater.update_done.connect(self._on_update_done)
        self.upd_check_btn.clicked.connect(self._update_check)
        self.upd_apply_btn.clicked.connect(self._update_apply)
        self.upd_cancel_btn.clicked.connect(self._updater.cancel)
        self._refresh_local_version()

        # --- behaviour
        beh_frame = QFrame()
        beh_frame.setFrameShape(QFrame.StyledPanel)
        bf = QFormLayout(beh_frame)
        self.close_combo = QComboBox()
        self.close_combo.addItems([
            _t("close_minimize"),
            _t("close_quit"),
            _t("close_ask"),
        ])
        idx = {"minimize": 0, "quit": 1, "ask": 2}.get(app_cfg.close_behavior, 0)
        self.close_combo.setCurrentIndex(idx)
        bf.addRow(_t("close_behavior"), self.close_combo)

        self.monitor_spin = QSpinBox()
        self.monitor_spin.setRange(1, 120)
        self.monitor_spin.setSuffix(" s")
        self.monitor_spin.setValue(int(app_cfg.monitor_interval_s))
        bf.addRow(_t("monitor_interval"), self.monitor_spin)

        self.stats_spin = QSpinBox()
        self.stats_spin.setRange(1, 60)
        self.stats_spin.setSuffix(" s")
        self.stats_spin.setValue(int(app_cfg.stats_interval_s))
        bf.addRow(_t("stats_interval"), self.stats_spin)

        self.tray_check = QCheckBox(_t("tray_enabled"))
        self.tray_check.setChecked(app_cfg.tray_enabled)
        bf.addRow(self.tray_check)

        # autostart : the app with the session, and/or basalt with the app
        auto_row = QHBoxLayout()
        self.autostart_app_check = QCheckBox(_t("autostart_app"))
        self.autostart_app_check.setChecked(app_cfg.autostart_app)
        self.autostart_app_check.setToolTip(_t("autostart_app_tip"))
        self.autostart_basalt_check = QCheckBox(_t("autostart_basalt"))
        self.autostart_basalt_check.setChecked(app_cfg.autostart_basalt)
        self.autostart_basalt_check.setToolTip(_t("autostart_basalt_tip"))
        auto_row.addWidget(self.autostart_app_check)
        auto_row.addWidget(self.autostart_basalt_check)
        auto_row.addStretch(1)
        bf.addRow(auto_row)

        # --- language
        lang_row = QHBoxLayout()
        lang_row.addWidget(QLabel(_t("lang_label")))
        self.lang_combo = QComboBox()
        for _key, _code in (("lang_fr", "fr"), ("lang_en", "en"),
                            ("lang_de", "de"), ("lang_es", "es")):
            self.lang_combo.addItem(_t(_key), _code)
        cur = i18n.get_language()
        self.lang_combo.setCurrentIndex(
            max(0, self.lang_combo.findData(cur)))
        self.lang_combo.currentIndexChanged.connect(self._on_language)
        lang_row.addWidget(self.lang_combo)
        lang_row.addStretch(1)
        bf.addRow(lang_row)
        lay.addWidget(beh_frame)

        # --- actions : "Apply" then, in a box below,
        #     "Restart" (same size, same left edge) + the checkbox
        btn_save = QPushButton(_t("apply_save"))
        btn_save.setToolTip(_t("apply_save_tip"))
        save_row = QHBoxLayout()
        # +1 px on the left : "Apply" is thus aligned with the content of
        # the box below (whose 1 px border occupies the first px)
        save_row.setContentsMargins(1, 0, 0, 0)
        save_row.addWidget(btn_save)
        save_row.addStretch(1)
        lay.addLayout(save_row)

        rst_frame = QFrame()
        rst_frame.setFrameShape(QFrame.StyledPanel)
        rf = QHBoxLayout(rst_frame)
        rf.setContentsMargins(0, 6, 6, 6)
        btn_restart = QPushButton(_t("restart_app"))
        btn_restart.setToolTip(_t("restart_app_tip"))
        self.restart_basalt_check = QCheckBox(_t("restart_basalt"))
        self.restart_basalt_check.setToolTip(_t("restart_basalt_tip"))
        rf.addWidget(btn_restart)
        rf.addWidget(self.restart_basalt_check)
        rf.addStretch(1)
        lay.addWidget(rst_frame)

        rst2 = QHBoxLayout()
        btn_reset = QPushButton(_t("reset_app"))
        btn_reset.setToolTip(_t("reset_app_tip"))
        btn_reset.setStyleSheet(
            "QPushButton { background-color: #e74c3c; color: white; }")
        rst2.addWidget(btn_reset)
        rst2.addStretch(1)
        lay.addLayout(rst2)

        # the three buttons exactly the same size, one below the other
        _bw = max(btn_save.sizeHint().width(), btn_restart.sizeHint().width(),
                  btn_reset.sizeHint().width())
        _bh = max(btn_save.sizeHint().height(), btn_restart.sizeHint().height(),
                  btn_reset.sizeHint().height())
        btn_save.setFixedSize(_bw, _bh)
        btn_restart.setFixedSize(_bw, _bh)
        btn_reset.setFixedSize(_bw, _bh)

        self.status = QLabel("")
        lay.addWidget(self.status)
        lay.addStretch(1)

        # version number, centered at the bottom of the tab
        ver = QLabel(f"Basalt-O-Matic {APP_VERSION}")
        ver.setAlignment(Qt.AlignCenter)
        lay.addWidget(ver)

        btn_save.clicked.connect(self.apply)
        btn_restart.clicked.connect(self._ask_restart)
        btn_reset.clicked.connect(self._reset_app)

    def _on_language(self, _index: int):
        """Changes the language and requests an interface rebuild."""
        lang = self.lang_combo.currentData()
        if lang and lang != i18n.get_language():
            i18n.set_language(lang)
            self.language_changed.emit()

    # ------------------------------------------------------------ helpers

    # ------------------------------------------------- basalt update

    def reload_basalt(self):
        """Re-reads app_cfg.basalt into the Settings fields (after the wizard)."""
        b = self.app_cfg.basalt
        w = self._widgets
        if ("basalt", "binary") in w:
            w[("basalt", "binary")].setText(b.binary)
        if ("basalt", "config_file") in w:
            w[("basalt", "config_file")].setText(b.config_file)
        if ("basalt", "port") in w:
            w[("basalt", "port")].setValue(b.port)

    def _basalt_dir(self) -> str:
        """basalt repo directory (derived from the config file)."""
        cfg = self.app_cfg.basalt
        cfg_file = cfg.config_file or self.app_cfg.basalt_defaults()["config_file"]
        return os.path.dirname(cfg_file)

    def _refresh_local_version(self):
        """Installed version (release marker or git), without network."""
        version, source = read_installed_version(self._basalt_dir())
        if version:
            where = {"release": _t("update_where_release"),
                     "git": _t("update_where_git")}.get(source, "")
            self.upd_version.setText(
                _t("update_version", version=version, where=where))
        else:
            self.upd_version.setText(_t("update_version_unknown"))

    def _upd_status(self, msg: str, color: str = ""):
        self.upd_status.setText(msg)
        self.upd_status.setStyleSheet(f"color: {color};" if color else "")

    def _update_check(self):
        if self._updater.busy:
            return
        self._updater.basalt_dir = self._basalt_dir()
        self.upd_check_btn.setEnabled(False)
        self._upd_status(_t("update_checking"), COLOR_GREY)
        self._updater.check()

    def _on_update_info(self, info):
        self.upd_check_btn.setEnabled(True)
        if not info.ok:
            self._upd_status(info.error, COLOR_RED)
            return
        self._refresh_local_version()
        if info.up_to_date:
            self.upd_apply_btn.setEnabled(False)
            self._upd_status(
                _t("update_up_to_date", version=info.release), COLOR_GREEN)
            return
        if not info.asset_url:
            # platform without a release archive (basalt only publishes
            # for linux/windows x64/arm64)
            self.upd_apply_btn.setEnabled(False)
            self._upd_status(
                _t("update_no_asset", platform=platform_key() or "?"),
                COLOR_ORANGE)
            return
        msg = _t("update_release_available",
                 release=info.release, installed=info.describe or "?")
        self.upd_apply_btn.setEnabled(True)
        self._upd_status(msg, COLOR_ORANGE)

    def _update_apply(self):
        if self._updater.busy:
            return
        self._updater.basalt_dir = self._basalt_dir()
        self.upd_log.clear()
        self.upd_log.setVisible(True)
        self.upd_cancel_btn.setVisible(True)
        self.upd_check_btn.setEnabled(False)
        self.upd_apply_btn.setEnabled(False)
        # the recompiled binary must not be running
        sp = self.procs.get("basalt")
        self._restart_after_update = False
        if sp is not None and sp.is_active():
            sp.stop()  # like the Stop button : synchronous (SIGTERM → SIGKILL)
            self._restart_after_update = True
            self._on_update_line(_t("update_service_stopped"))
        self._upd_status(_t("update_running"), COLOR_GREY)
        self._updater.update()

    def _on_update_line(self, line: str):
        self.upd_log.append(line)
        # follows the bottom of the log if the user has not scrolled
        sb = self.upd_log.verticalScrollBar()
        if sb.value() >= sb.maximum() - 40:
            sb.setValue(sb.maximum())

    def _on_update_done(self, ok: bool, msg: str):
        self.upd_cancel_btn.setVisible(False)
        self.upd_check_btn.setEnabled(True)
        self.upd_apply_btn.setEnabled(False)
        if ok and self._restart_after_update:
            self._restart_after_update = False
            sp = self.procs.get("basalt")
            if sp is not None:
                sp.start()
                self._on_update_line(_t("update_service_restarted"))
        self._upd_status(msg, COLOR_GREEN if ok else COLOR_RED)
        self._refresh_local_version()

    def apply(self):
        cfg = self.app_cfg
        # basalt
        cfg.basalt.binary = self._find_widget("basalt", "binary").text().strip()
        cfg.basalt.config_file = self._find_widget("basalt", "config_file").text().strip()
        cfg.basalt.port = self._find_widget("basalt", "port").value()
        cfg.basalt.extra_args = self._find_widget("basalt", "extra_args").text().split()
        # behaviour
        cfg.close_behavior = ["minimize", "quit", "ask"][self.close_combo.currentIndex()]
        cfg.monitor_interval_s = float(self.monitor_spin.value())
        cfg.stats_interval_s = float(self.stats_spin.value())
        cfg.tray_enabled = self.tray_check.isChecked()
        cfg.autostart_app = self.autostart_app_check.isChecked()
        cfg.autostart_basalt = self.autostart_basalt_check.isChecked()
        cfg.update_url = self.update_url_edit.text().strip()
        self._updater.repo_url = cfg.update_url   # applied hot
        try:
            cfg.write_autostart(cfg.autostart_app)
            cfg.save()
            self.status.setText(_t("settings_saved"))
            self.status.setStyleSheet(f"color: {COLOR_GREEN};")
        except OSError as e:
            self.status.setText(_t("write_error", err=e))
            self.status.setStyleSheet(f"color: {COLOR_RED};")
            return
        self.settings_changed.emit()

    def _ask_restart(self):
        """Confirmation then app restart request."""
        also_basalt = self.restart_basalt_check.isChecked()
        sp = self.procs.get("basalt")
        basalt_running = sp is not None and sp.is_active()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(_t("restart_title"))
        box.setText(_t("restart_question"))
        if also_basalt and basalt_running:
            box.setInformativeText(_t("restart_info_basalt_restart"))
        elif also_basalt:
            box.setInformativeText(_t("restart_info_basalt_start"))
        else:
            box.setInformativeText(_t("restart_info_keep"))
        btn_restart = box.addButton(_t("restart_btn"), QMessageBox.AcceptRole)
        box.addButton(_t("cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(btn_restart)
        box.exec()
        if box.clickedButton() is not btn_restart:
            return
        self.restart_requested.emit(also_basalt)

    def _reset_app(self):
        """Erases ~/.config/basalt-o-matic/, stops basalt and relaunches the
        app (the first-install wizard will run again)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(_t("reset_app"))
        box.setText(_t("reset_question"))
        box.setInformativeText(_t("reset_info"))
        btn_ok = box.addButton(_t("reset_btn"), QMessageBox.AcceptRole)
        box.addButton(_t("cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(btn_ok)
        box.exec()
        if box.clickedButton() is not btn_ok:
            return
        sp = self.procs.get("basalt")
        if sp is not None and sp.is_active():
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                sp.stop()
            finally:
                QApplication.restoreOverrideCursor()
        shutil.rmtree(appconfig.CONFIG_DIR, ignore_errors=True)
        cmd = _relaunch_command()
        shell_cmd = "sleep 0.6 && exec " + " ".join(shlex.quote(c) for c in cmd)
        ok, _pid = QProcess.startDetached("/bin/sh", ["-c", shell_cmd])
        if not ok:
            self.status_bar.showMessage(_t("restart_failed"), 10000)
            return
        self._quitting = True  # closeEvent : no new question
        if hasattr(self, "tray"):
            self.tray.hide()
        QApplication.quit()

    def _find_widget(self, service: str, key: str) -> QLineEdit:
        return self._widgets[(service, key)]


class BasaltInstallWizard(QWizard):
    """First-setup wizard (no basalt config at
    launch) : install the latest release (folder chosen in the
    next window) or target an existing install ; default config
    generated in the install folder (question if a file already
    exists) ; models folder (by default inside the
    install directory) with a list of present models ; port tested via a
    dedicated button."""

    def __init__(self, win: "MainWindow", parent=None):
        super().__init__(parent)
        self.win = win
        cfg = win.app_cfg
        self._use_file = False  # use the chosen config as-is
        self._mdir_touched = False  # models folder edited by hand
        self.setWindowTitle(_t("wizard_title"))
        # default paths if the current config is empty
        _defs = cfg.basalt_defaults()
        default_cfg_file = cfg.basalt.config_file or _defs["config_file"]

        # --- page 0 : install or target an existing install
        p0 = QWizardPage()
        v0 = QVBoxLayout(p0)
        info = QLabel(_t("wizard_missing",
                         path=f"<code>{default_cfg_file}</code>"))
        info.setTextFormat(Qt.RichText)
        v0.addWidget(info)
        self.dl_radio = QRadioButton(_t("wizard_download"))
        self.dl_radio.setChecked(True)
        v0.addWidget(self.dl_radio)
        v0.addWidget(QLabel(_t("wizard_download_info",
                               repo=cfg.update_url,
                               platform=platform_key() or "?")))
        self.ex_radio = QRadioButton(_t("wizard_existing"))
        v0.addWidget(self.ex_radio)
        self.bin_edit = QLineEdit("")
        self.bin_edit.setReadOnly(True)
        self.cfg_edit = QLineEdit("")
        self.cfg_edit.setReadOnly(True)
        for lbl, ed, title in ((_t("wizard_bin"), self.bin_edit,
                                _t("choose_bin")),
                               (_t("wizard_cfg"), self.cfg_edit,
                                _t("choose_cfg"))):
            row = QHBoxLayout()
            row.addWidget(QLabel(lbl))
            row.addWidget(ed, 1)
            btn = QPushButton("…")

            def _pick(_c=False, ed=ed, title=title):
                p = QFileDialog.getOpenFileName(self, title, ed.text())[0]
                if p:
                    ed.setText(p)
                if ed is self.cfg_edit:
                    self._maybe_use_file()

            btn.clicked.connect(_pick)
            row.addWidget(btn)
            v0.addLayout(row)
        self.setPage(0, p0)

        # --- page 1 : hardware / software prerequisites
        p1 = QWizardPage()
        v1 = QVBoxLayout(p1)
        v1.addWidget(QLabel(f"<b>{_t('wizard_prereq_page')}</b>"))
        v1.addWidget(QLabel(f"<b>{_t('prereq_hw')}</b>"))
        self._prereq_hw: list[QLabel] = []
        for _ in range(2):  # GPU, AVX2
            lbl = QLabel("")
            v1.addWidget(lbl)
            self._prereq_hw.append(lbl)
        v1.addWidget(QLabel(f"<b>{_t('prereq_sw')}</b>"))
        self._prereq_sw: list[QLabel] = []
        for _ in range(4):  # driver, cuBLAS, glibc, uv
            lbl = QLabel("")
            v1.addWidget(lbl)
            self._prereq_sw.append(lbl)
        pr_btn = QPushButton(_t("wizard_prereq_recheck"))
        pr_btn.clicked.connect(self._refresh_prereqs)
        v1.addWidget(pr_btn)
        v1.addStretch(1)
        self._prereqs_ok = True
        self.currentIdChanged.connect(self._update_next_btn)
        self._refresh_prereqs()
        self.setPage(1, p1)

        # --- page 2 : install folder (download only)
        p1 = QWizardPage()
        v1 = QVBoxLayout(p1)
        v1.addWidget(QLabel(f"<b>{_t('wizard_install_page')}</b>"))
        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel(_t("wizard_dir")))
        self.dir_edit = QLineEdit("")
        self.dir_edit.setReadOnly(True)
        dir_btn = QPushButton("…")
        dir_btn.clicked.connect(
            lambda _c: self.dir_edit.setText(
                _choose_dir(self, _t("choose_dir"), self.dir_edit.text())
                or self.dir_edit.text()))
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(dir_btn)
        v1.addLayout(dir_row)
        self.setPage(2, p1)

        # --- page 3 : default config + tested port
        p2 = QWizardPage()
        v2 = QVBoxLayout(p2)
        v2.addWidget(QLabel(f"<b>{_t('wizard_cfg_page')}</b>"))
        self.tpl_check = QCheckBox(_t("wizard_template"))
        self.tpl_check.setChecked(not os.path.exists(cfg.basalt.config_file))
        v2.addWidget(self.tpl_check)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel(_t("wizard_port")))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(cfg.basalt.port or 8080))
        port_row.addWidget(self.port_spin)
        self.port_btn = QPushButton(_t("wizard_port_test"))
        self.port_btn.setToolTip(_t("wizard_port_test_tip"))
        self.port_btn.clicked.connect(self._test_port)
        port_row.addWidget(self.port_btn)
        port_row.addStretch(1)
        v2.addLayout(port_row)
        self.setPage(3, p2)

        # --- page 4 : models (folder, present, HF)
        p3 = QWizardPage()
        v3 = QVBoxLayout(p3)
        v3.addWidget(QLabel(f"<b>{_t('wizard_models_page')}</b>"))
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel(_t("wizard_models_dir")))
        self.mdir_edit = QLineEdit("")
        self.mdir_edit.setReadOnly(True)
        mbtn = QPushButton("…")
        mbtn.clicked.connect(
            lambda _c: self.mdir_edit.setText(
                _choose_dir(self, _t("choose_dir"), self.mdir_edit.text())
                or self.mdir_edit.text()))
        mrow.addWidget(self.mdir_edit, 1)
        mrow.addWidget(mbtn)
        v3.addLayout(mrow)
        prow = QHBoxLayout()
        prow.addWidget(QLabel(_t("wizard_present")))
        self.present_combo = QComboBox()
        prow.addWidget(self.present_combo, 1)
        v3.addLayout(prow)
        self.mdir_edit.textChanged.connect(self._on_mdir_user_changed)
        self._refresh_present()
        self.setPage(4, p3)
        # the models folder follows the install directory until
        # the user edits it manually
        self.dir_edit.textChanged.connect(self._sync_models_dir)
        self.cfg_edit.textChanged.connect(self._sync_models_dir)
        self.dl_radio.toggled.connect(self._sync_models_dir)
        self.ex_radio.toggled.connect(self._sync_models_dir)

    # ------------------------------------------------------------- internal

    def _default_models_dir(self) -> str:
        """Default models folder : <install directory>/models.
        Install directory = chosen folder (download) or folder of the
        config file (existing install)."""
        if self.dl_radio.isChecked():
            base = self.dir_edit.text().strip()
        else:
            base = os.path.dirname(self.cfg_edit.text().strip())
        return os.path.join(base, "models") if base else ""

    def _sync_models_dir(self):
        """Follows the install directory until the user has manually
        edited the models folder."""
        if self._mdir_touched:
            return
        d = self._default_models_dir()
        if d and d != self.mdir_edit.text():
            self.mdir_edit.blockSignals(True)
            self.mdir_edit.setText(d)
            self.mdir_edit.blockSignals(False)
        self._refresh_present()

    def _on_mdir_user_changed(self):
        self._mdir_touched = True
        self._refresh_present()

    @staticmethod
    def _check_prereqs() -> list[tuple[bool, str, str]]:
        """Hardware / software prerequisites of basalt :
        (ok, label key, detail)."""
        res: list[tuple[bool, str, str]] = []
        # NVIDIA GPU, driver and compute capability via nvidia-smi
        gpu = drv = cap = ""
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,driver_version,compute_cap",
                 "--format=csv,noheader"],
                capture_output=True, text=True, timeout=5).stdout
            if out.strip():
                gpu, drv, cap = [p.strip()
                                 for p in out.splitlines()[0].split(",")]
        except Exception:  # noqa: BLE001  (no nvidia-smi : check fails)
            pass
        res.append((bool(gpu) and cap.startswith("12."), "prereq_gpu", gpu))
        drv_ok = False
        try:
            drv_ok = int(drv.split(".")[0]) >= 580
        except ValueError:
            pass
        res.append((drv_ok, "prereq_driver", drv))
        # cuBLAS loaded at runtime by basalt : CUDA 13 library in the ld cache ?
        cublas = False
        try:
            cublas = "libcublas.so.13" in subprocess.run(
                ["ldconfig", "-p"], capture_output=True,
                text=True, timeout=5).stdout
        except Exception:  # noqa: BLE001
            pass
        res.append((cublas, "prereq_cublas", ""))
        # glibc of the prebuilt archives : 2.38+
        import platform
        lib, ver = platform.libc_ver()
        glibc_ok = False
        try:
            glibc_ok = lib == "glibc" and tuple(
                int(x) for x in ver.split(".")[:2]) >= (2, 38)
        except ValueError:
            pass
        res.append((glibc_ok, "prereq_glibc", f"{lib} {ver}".strip()))
        # AVX2 (x86-64 prebuilt archives)
        try:
            avx2 = "avx2" in open("/proc/cpuinfo", encoding="utf-8").read()
        except OSError:
            avx2 = False
        res.append((avx2, "prereq_avx2", ""))
        # uv : creates the Python environment of the installed archive
        uv = bool(shutil.which("uv")) or os.path.exists(
            os.path.expanduser("~/.local/bin/uv"))
        res.append((uv, "prereq_uv", ""))
        return res

    def _update_next_btn(self):
        """Grays out "Next" on the prerequisites page until every
        check passes."""
        self.button(QWizard.NextButton).setEnabled(
            self.currentId() != 1 or self._prereqs_ok)

    def _refresh_prereqs(self):
        """Fills the hardware / software sections of the
        prerequisites page with the current check result."""
        res = {key: (ok, detail) for ok, key, detail in self._check_prereqs()}
        self._prereqs_ok = all(ok for ok, _ in res.values())
        self._update_next_btn()
        for lbl, key in zip(self._prereq_hw, ("prereq_gpu", "prereq_avx2")):
            ok, detail = res.get(key, (False, ""))
            lbl.setText(("✅" if ok else "❌") + " " + _t(key)
                        + (f"  ({detail})" if detail else ""))
        for lbl, key in zip(self._prereq_sw,
                            ("prereq_driver", "prereq_cublas",
                             "prereq_glibc", "prereq_uv")):
            ok, detail = res.get(key, (False, ""))
            lbl.setText(("✅" if ok else "❌") + " " + _t(key)
                        + (f"  ({detail})" if detail else ""))

    def _maybe_use_file(self):
        """Chosen config file already filled : offer to use its
        information (port, models folder) instead of asking again."""
        p = self.cfg_edit.text().strip()
        if not p or not os.path.isfile(p):
            return
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        models = data.get("models") or []
        port = (data.get("server") or {}).get("port")
        if not models or not models[0].get("model") or not port:
            return  # not "well filled" : continue the wizard normally
        reply = QMessageBox.question(
            self, _t("wizard_title"), _t("wizard_use_file", path=p),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return
        self._use_file = True
        self.port_spin.setValue(int(port))
        m = models[0]["model"]
        base = os.path.dirname(p)
        d = os.path.dirname(m) if os.path.isabs(m) \
            else os.path.join(base, os.path.dirname(m))
        self.mdir_edit.blockSignals(True)
        self.mdir_edit.setText(d or base)
        self.mdir_edit.blockSignals(False)
        self._refresh_present()
        # finish directly : no more questions to ask
        self.accept()

    def nextId(self):
        """Page order : choice -> prerequisites -> install folder
        (download only) -> config -> models. On the last page we
        return -1 so QWizard shows "Finish" and disables "Next"."""
        cur = self.currentId()
        if cur in (0, -1):  # -1 : not shown yet -> handle page 0
            return 1
        if cur == 1:  # prerequisites : install folder only for download
            return 2 if self.dl_radio.isChecked() else 3
        nxt = cur + 1
        return nxt if nxt <= 4 else -1

    def _refresh_present(self):
        """Lists the .basalt present in the chosen models folder."""
        d = self.mdir_edit.text().strip()
        try:
            files = sorted(f for f in os.listdir(d) if f.endswith(".basalt")) \
                if os.path.isdir(d) else []
        except OSError:
            files = []
        self.present_combo.clear()
        self.present_combo.addItems(files)

    @staticmethod
    def _port_free(port: int) -> bool:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            return s.connect_ex(("127.0.0.1", port)) != 0
        except OSError:
            return False
        finally:
            s.close()

    def _test_port(self):
        """Tests the chosen port ; if taken, proposes another free one (retested)."""
        p = self.port_spin.value()
        if self._port_free(p):
            QMessageBox.information(self, _t("wizard_title"),
                                    _t("wizard_port_free", port=p))
            return
        cand = p + 1
        while cand < 65535 and not self._port_free(cand):
            cand += 1
        reply = QMessageBox.question(
            self, _t("wizard_title"),
            _t("wizard_port_used", port=p, alt=cand),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply == QMessageBox.Yes:
            self.port_spin.setValue(cand)
            QMessageBox.information(self, _t("wizard_title"),
                                    _t("wizard_port_free", port=cand))

    def _template_model(self) -> str:
        """Path of the chosen present model, else empty (placeholder)."""
        m = self.present_combo.currentText()
        return os.path.join(self.mdir_edit.text().strip(), m) if m else ""

    def accept(self):
        cfg = self.win.app_cfg
        if self._use_file:
            # chosen config used as-is : port and models folder
            # already deduced from the file, do not overwrite it
            cfg.basalt.binary = self.bin_edit.text().strip()
            cfg.basalt.config_file = self.cfg_edit.text().strip()
            cfg.basalt.port = self.port_spin.value()
            cfg.models_dir = self.mdir_edit.text().strip()
            if cfg.models_dir:
                try:
                    os.makedirs(cfg.models_dir, exist_ok=True)
                except OSError:
                    pass
            try:
                cfg.save()
            except OSError:
                pass
            self.win._apply_service_paths()
            self.win.tabs.widget(1).set_models_dir(cfg.models_dir)
            self.win.models_tab.set_models_dir(cfg.models_dir)
            self.win.settings_tab.reload_basalt()
            super().accept()
            return
        if self.dl_radio.isChecked():
            d = self.dir_edit.text().strip()
            cfg.basalt.binary = os.path.join(d, "bin", "basalt")
            cfg.basalt.config_file = os.path.join(d, "basalt_config.json")
        else:
            cfg.basalt.binary = self.bin_edit.text().strip()
            cfg.basalt.config_file = self.cfg_edit.text().strip()
        cfg.basalt.port = self.port_spin.value()
        cfg.models_dir = self.mdir_edit.text().strip()
        if cfg.models_dir:
            try:
                os.makedirs(cfg.models_dir, exist_ok=True)
            except OSError:
                pass

        # default config : download -> generated if absent, else ask ;
        # existing install -> overwrite as if it did not exist
        cfg_path = cfg.basalt.config_file
        if self.dl_radio.isChecked():
            write_tpl = self.tpl_check.isChecked() and not os.path.exists(cfg_path)
            if self.tpl_check.isChecked() and os.path.exists(cfg_path):
                reply = QMessageBox.question(
                    self, _t("wizard_title"),
                    _t("wizard_cfg_exists", path=cfg_path),
                    QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                    QMessageBox.No)
                if reply == QMessageBox.Cancel:
                    return
                write_tpl = reply == QMessageBox.Yes
        else:
            write_tpl = self.tpl_check.isChecked()
        try:
            cfg.save()
        except OSError:
            pass
        self.win._apply_service_paths()
        self.win.tabs.widget(1).set_models_dir(cfg.models_dir)
        self.win.models_tab.set_models_dir(cfg.models_dir)
        self.win.settings_tab.reload_basalt()
        if self.dl_radio.isChecked():
            self.win.settings_tab._updater.basalt_dir = \
                os.path.dirname(cfg_path)
            self.win.settings_tab._updater.update(
                default_config=cfg_path if write_tpl else "",
                model=self._template_model(),
                port=self.port_spin.value())
        elif write_tpl:
            try:
                os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(default_config_template(
                        self._template_model(), self.port_spin.value()),
                        f, indent=2, ensure_ascii=False)
                    f.write("\n")
            except OSError:
                pass
        super().accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(820, 640)

        self._kwin_js: str | None = None   # KWin activation script (lazy)

        self.app_cfg = appconfig.AppConfig.load()

        svc0 = build_services(self.app_cfg)["basalt"]
        # basalt folder = config file folder (base of relative paths)
        self.basalt_dir = svc0.cwd
        self.basalt_cfg = svc0.args[svc0.args.index("--config") + 1] \
            if "--config" in svc0.args else \
            os.path.join(self.basalt_dir, "basalt_config.json")

        # services
        self._svc_defs = build_services(self.app_cfg)
        self.procs = {k: ServiceProcess(v, self) for k, v in self._svc_defs.items()}
        self.monitor = Monitor({k: v.service for k, v in self.procs.items()})

        # tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(ControllerTab(self.procs, self), _t("tab_controller"))
        self.tabs.addTab(ConfigTab(self.basalt_cfg, self.basalt_dir, self), _t("tab_config"))
        self.models_tab = ModelsTab(self.basalt_dir, self.app_cfg, self.basalt_cfg, self)
        self.tabs.addTab(self.models_tab, _t("tab_models"))
        # refreshes the Config tab listing after download/deletion
        self.models_tab.local_changed.connect(
            lambda: self.tabs.widget(1).refresh_model_list()
        )
        # the folder chosen in ModelsTab also applies to the Config tab
        self.models_tab.models_dir_changed.connect(
            lambda d: self.tabs.widget(1).set_models_dir(d)
        )
        # if ModelsTab rewrites the basalt config, the JSON editor reloads
        self.models_tab.basalt_config_updated.connect(
            lambda: self.tabs.widget(1).reload()
        )
        # ConfigTab lists the persisted folder (not only the default)
        self.tabs.widget(1).set_models_dir(
            self.app_cfg.models_dir_resolved(self.basalt_dir))
        self.tabs.addTab(MonitorTab(self.procs, self.monitor, self.basalt_cfg, self), _t("tab_monitor"))
        self.settings_tab = SettingsTab(self.app_cfg, self.procs, self)
        self.tabs.addTab(self.settings_tab, _t("tab_settings"))
        self.settings_tab.settings_changed.connect(self._apply_settings)
        self.settings_tab.language_changed.connect(self._rebuild_ui)
        self.settings_tab.restart_requested.connect(self._restart_app)
        self.setCentralWidget(self.tabs)

        # status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self._tray_status = QLabel("-")
        self.status_bar.addPermanentWidget(self._tray_status)

        # service state monitoring (5 s)
        self.monitor_timer = QTimer(self)
        self.monitor_timer.setInterval(5000)
        self.monitor_timer.timeout.connect(self._poll_monitor)
        self.monitor_timer.start()

        # Monitor tab fine monitoring (2 s)
        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(2000)
        self.stats_timer.timeout.connect(lambda: self.tabs.widget(3).refresh())
        self.stats_timer.start()

        # dynamic window icon
        self.icon_timer = QTimer(self)
        self.icon_timer.setInterval(2000)
        self.icon_timer.timeout.connect(self._update_window_icon)
        self.icon_timer.start()

        # re-detects services started/stopped manually while the app runs
        self.adopt_timer = QTimer(self)
        self.adopt_timer.setInterval(5000)
        self.adopt_timer.timeout.connect(self._poll_adoption)
        self.adopt_timer.start()

        # Plasma systray icon with right-click menu
        self._setup_tray()

        # detection of services already started externally (after the tabs)
        self._adopt_running_services()

        self._poll_monitor()
        self.tabs.widget(3).refresh()

    def _rebuild_ui(self):
        """Rebuilds the whole interface in the current language."""
        current = self.tabs.currentIndex()
        self.tabs.clear()
        self.procs = {k: ServiceProcess(v, self)
                      for k, v in self._svc_defs.items()}
        self.monitor.services = {k: v.service for k, v in self.procs.items()}
        self.tabs.addTab(ControllerTab(self.procs, self), _t("tab_controller"))
        self.tabs.addTab(ConfigTab(self.basalt_cfg, self.basalt_dir, self), _t("tab_config"))
        self.models_tab = ModelsTab(self.basalt_dir, self.app_cfg, self.basalt_cfg, self)
        self.tabs.addTab(self.models_tab, _t("tab_models"))
        self.models_tab.local_changed.connect(
            lambda: self.tabs.widget(1).refresh_model_list()
        )
        self.models_tab.models_dir_changed.connect(
            lambda d: self.tabs.widget(1).set_models_dir(d)
        )
        self.models_tab.basalt_config_updated.connect(
            lambda: self.tabs.widget(1).reload()
        )
        self.tabs.widget(1).set_models_dir(
            self.app_cfg.models_dir_resolved(self.basalt_dir))
        self.tabs.addTab(MonitorTab(self.procs, self.monitor, self.basalt_cfg, self), _t("tab_monitor"))
        self.settings_tab = SettingsTab(self.app_cfg, self.procs, self)
        self.tabs.addTab(self.settings_tab, _t("tab_settings"))
        self.settings_tab.settings_changed.connect(self._apply_settings)
        self.settings_tab.language_changed.connect(self._rebuild_ui)
        self.settings_tab.restart_requested.connect(self._restart_app)
        self.tabs.setCurrentIndex(min(current, self.tabs.count() - 1))
        self.monitor_timer.timeout.disconnect()
        self.monitor_timer.timeout.connect(self._poll_monitor)
        self.stats_timer.timeout.disconnect()
        self.stats_timer.timeout.connect(lambda: self.tabs.widget(3).refresh())
        self.adopt_timer.timeout.disconnect()
        self.adopt_timer.timeout.connect(self._poll_adoption)
        self._adopt_running_services()
        self.tabs.widget(3).refresh()
        self._tray_update()

    def _adopt_running_services(self) -> None:
        for key, sp in self.procs.items():
            if sp.is_active():
                continue
            port = sp.service.port
            if port and self.monitor.check(key, sp.service)["online"]:
                sp.adopt()

    def _poll_adoption(self) -> None:
        results = self.monitor.check_all()
        for key, sp in self.procs.items():
            online = results.get(key, {}).get("online", False)
            if sp.state == "stopped" and online:
                sp.adopt()
            elif sp.is_externally_managed() and not online:
                sp._set_state("stopped")

    def _apply_window_icon(self):
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        states = [self.procs[k].state for k in self.procs]
        n = len(states)
        r = 26
        for i, st in enumerate(states):
            color = QColor(STATUS_COLORS[st])
            cx = 8 + i * (56 - r) // max(1, n - 1) if n > 1 else 19
            p.setBrush(color)
            p.setPen(Qt.NoPen)
            p.drawEllipse(cx, 19, r, r)
        p.end()
        self.setWindowIcon(QIcon(pm))

    # ------------------------------------------------------------- tray

    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(self)
        # tray icon : symbol alone (readable at 22 px), central part
        # colored per basalt state (set by _tray_update below)
        self._tray_menu = QMenu(self)
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(self._tray_activated)
        # per-service actions : Start / Stop
        self._tray_actions: dict[str, dict[str, QAction]] = {}
        for key, sp in self.procs.items():
            grp = {}
            act_start = QAction(_t("tray_start", name=sp.service.name), self)
            act_stop = QAction(_t("tray_stop", name=sp.service.name), self)
            act_start.triggered.connect(lambda _, k=key: self.procs[k].start())
            act_stop.triggered.connect(lambda _, k=key: self.procs[k].stop())
            self._tray_menu.addAction(act_start)
            self._tray_menu.addAction(act_stop)
            grp["start"], grp["stop"] = act_start, act_stop
            self._tray_actions[key] = grp
            sp.state_changed.connect(lambda s, k=key: self._tray_update())
        self._tray_menu.addSeparator()
        act_api = QAction(_t("tray_open_api"), self)
        act_api.triggered.connect(lambda: _open_url(self._basalt_url()))
        self._tray_menu.addAction(act_api)
        self._tray_menu.addSeparator()
        act_show = QAction(_t("tray_open_app", app=APP_NAME), self)
        act_show.triggered.connect(self._show_window)
        self._tray_menu.addAction(act_show)
        act_quit = QAction(_t("tray_quit"), self)
        act_quit.triggered.connect(self.quit_app)
        self._tray_menu.addAction(act_quit)
        self._tray_update()
        self.tray.show()

    def _basalt_url(self) -> str:
        try:
            cfg = config_editor.read_config(self.basalt_cfg)
            return config_editor.get_server_url(cfg)
        except Exception:  # noqa: BLE001
            return "http://127.0.0.1:8081"

    def _show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._activate_on_wayland()

    # Under Wayland, KWin ignores activateWindow()/raise_() : a client cannot
    # take focus on its own. We then go through KWin scripting
    # (org.kde.KWin), which really brings the window to the front.
    _KWIN_JS = ("(function(){var ws=workspace.windowList();"
                "for(var i=0;i<ws.length;i++){"
                "if(ws[i].pid===@PID@&&ws[i].normalWindow)"
                "{workspace.activeWindow=ws[i];return;}}})()")

    def _kwin_js_path(self) -> str:
        """Path (unique per process) of the KWin activation script."""
        if self._kwin_js is None:
            fd, path = tempfile.mkstemp(prefix="basalt-o-matic-kwin-", suffix=".js")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(self._KWIN_JS.replace("@PID@", str(os.getpid())))
            self._kwin_js = path
            atexit.register(lambda p=path: os.path.exists(p) and os.unlink(p))
        return self._kwin_js

    def _activate_on_wayland(self):
        if QGuiApplication.platformName() != "wayland":
            return  # X11 : activateWindow() already works
        try:
            path = self._kwin_js_path()
            bus = QDBusConnection.sessionBus()
            for member, args in (("loadScript", [path]), ("start", [])):
                msg = QDBusMessage.createMethodCall(
                    "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting",
                    member)
                msg.setArguments(args)
                bus.call(msg)
        except Exception:  # noqa: BLE001  (KWin absent : ignore)
            pass

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:  # left click : toggle
            # window visible and not minimized -> minimize to tray ;
            # otherwise show it in the foreground
            if self.isVisible():
                self.hide()   # hides from the taskbar, tray icon remains
            else:
                self._show_window()

    def _tray_update(self):
        if not hasattr(self, "tray"):
            return
        # the symbol stays fixed ; its central part follows the basalt state
        # (green if running, red if stopped, orange during transition)
        sp = self.procs.get("basalt") or next(iter(self.procs.values()), None)
        if sp is not None:
            self.tray.setIcon(make_tray_icon(sp.state))
        tooltip = " | ".join(
            f"{sp.service.name} : {_t('status_' + sp.state)}"
            for sp in self.procs.values()
        )
        self.tray.setToolTip(f"{APP_NAME} - {tooltip}")
        for key, grp in self._tray_actions.items():
            st = self.procs[key].state
            active = st in ("starting", "running")
            grp["start"].setEnabled(not active)
            grp["stop"].setEnabled(active)

    def _update_window_icon(self):
        self._apply_window_icon()
        parts = []
        for k, sp in self.procs.items():
            mark = ("🟢" if sp.state == "running"
                    else ("🟠" if sp.state in ("starting", "stopping") else "⚫"))
            parts.append(f"{mark} {sp.service.name} : {_t('status_' + sp.state)}")
        self._tray_status.setText("   ".join(parts))

    def _poll_monitor(self):
        results = self.monitor.check_all()
        for key, sp in self.procs.items():
            if sp.state == "starting" and results.get(key, {}).get("online"):
                sp.mark_running()

    def autostart_services(self):
        """Starts the services whose port is closed ("Start basalt with
        Basalt-O-Matic" checkbox, or "also basalt" restart)."""
        for key, sp in self.procs.items():
            if sp.is_active():
                continue
            port = sp.service.port
            if port and not self.monitor.check(key, sp.service)["online"]:
                sp.start()

    def launch_install_wizard(self):
        """No basalt config at launch : install wizard."""
        wiz = BasaltInstallWizard(self, self)
        wiz.exec()

    def _apply_service_paths(self):
        """Rebuilds the service definition if paths/port changed
        (Settings → Apply) and propagates the config file to the tabs."""
        old_svc = self.procs["basalt"].service
        new_svc = build_services(self.app_cfg)["basalt"]
        changed = (old_svc.binary != new_svc.binary
                   or old_svc.args != new_svc.args
                   or old_svc.cwd != new_svc.cwd
                   or old_svc.port != new_svc.port
                   or old_svc.env != new_svc.env)
        if changed:
            self._svc_defs = {"basalt": new_svc}
            self.procs["basalt"].service = new_svc
            self.monitor.services = {k: v.service for k, v in self.procs.items()}
            if self.procs["basalt"].is_active():
                # the running process keeps its old command
                self.status_bar.showMessage(
                    _t("settings_paths_restart_hint"), 10000)
        # propagation of the config file (and derived folder) to the tabs
        old_cfg = self.basalt_cfg
        new_cfg = new_svc.args[new_svc.args.index("--config") + 1]
        self.basalt_cfg = new_cfg
        self.basalt_dir = new_svc.cwd or os.path.dirname(new_cfg)
        if os.path.abspath(new_cfg) != os.path.abspath(old_cfg):
            self.tabs.widget(1).set_config_path(new_cfg)   # Config
            self.tabs.widget(3).config_path = new_cfg      # Monitor
            self.models_tab.config_path = new_cfg
            self.models_tab.basalt_dir = self.basalt_dir
            self.models_tab.cache_dir = os.path.join(self.basalt_dir, ".hf-cache")
            self.models_tab.token_file = os.path.join(self.basalt_dir, ".hf-token")

    def _apply_settings(self):
        """Applies the modified settings hot (timers, tray, paths, folders)."""
        cfg = self.app_cfg
        self.monitor_timer.setInterval(int(cfg.monitor_interval_s * 1000))
        self.stats_timer.setInterval(int(cfg.stats_interval_s * 1000))
        self.adopt_timer.setInterval(int(cfg.monitor_interval_s * 1000))
        if hasattr(self, "tray"):
            if cfg.tray_enabled:
                self.tray.show()
            else:
                self.tray.hide()
        # basalt service paths (exe, config file, port, args)
        self._apply_service_paths()
        # models folder : both tabs follow the persisted value
        # (or the <basalt_dir>/models default if unset)
        mdir = cfg.models_dir_resolved(self.basalt_dir)
        self.models_tab.set_models_dir(mdir)   # emits models_dir_changed → Config
        self.tabs.widget(1).set_models_dir(mdir)

    def closeEvent(self, event):
        # already quitting (quit_app) : let it happen, no 2nd question
        if getattr(self, "_quitting", False):
            event.accept()
            return
        behavior = self.app_cfg.close_behavior
        if behavior == "quit":
            self.quit_app()
            event.ignore()
            return
        if behavior == "ask":
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(_t("close_title"))
            box.setText(_t("close_question"))
            box.setInformativeText(_t("close_info"))
            btn_min = box.addButton(_t("btn_minimize"), QMessageBox.AcceptRole)
            btn_quit = box.addButton(_t("btn_quit_app"), QMessageBox.DestructiveRole)
            box.addButton(_t("cancel"), QMessageBox.RejectRole)
            box.setDefaultButton(btn_min)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_quit:
                self.quit_app()
                event.ignore()
                return
            if clicked is not btn_min:  # Cancel or close
                event.ignore()
                return
            # btn_min : minimize
        # default behaviour : minimize to tray
        event.ignore()
        self.hide()

    def _restart_app(self, also_basalt: bool):
        """Restarts the app ; "also basalt" stops the service on the way,
        the new instance will restart it (--autostart-basalt)."""
        sp = self.procs.get("basalt")
        if also_basalt and sp is not None and sp.is_active():
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                sp.stop()
            finally:
                QApplication.restoreOverrideCursor()
        cmd = _relaunch_command()
        if also_basalt:
            cmd.append("--autostart-basalt")
        # the new instance starts with a slight delay : this instance must
        # first terminate to release the single-instance lock
        shell_cmd = "sleep 0.6 && exec " + " ".join(shlex.quote(c) for c in cmd)
        ok, _pid = QProcess.startDetached("/bin/sh", ["-c", shell_cmd])
        if not ok:
            self.status_bar.showMessage(_t("restart_failed"), 10000)
            return
        self._quitting = True  # closeEvent : no new question
        if hasattr(self, "tray"):
            self.tray.hide()
        QApplication.quit()

    def quit_app(self):
        """Really quits (tray menu "Quit") : offers to stop the running
        services (no question if none is running).

        NB : a flag prevents the window close triggered by
        QApplication.quit() from asking again in turn (double question).
        """
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        active = [sp for sp in self.procs.values() if sp.is_active()]
        if active:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(_t("quit_title"))
            box.setText(_t("quit_question"))
            box.setInformativeText(_t("quit_info"))
            btn_stop = box.addButton(_t("btn_stop_quit"), QMessageBox.DestructiveRole)
            btn_keep = box.addButton(_t("btn_keep_quit"), QMessageBox.AcceptRole)
            box.addButton(_t("cancel"), QMessageBox.RejectRole)
            box.setDefaultButton(btn_keep)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_stop:
                for sp in active:
                    sp.stop()
            elif clicked is btn_keep:
                pass  # quits without stopping
            else:  # Cancel
                self._quitting = False
                return
        # no active service (or choice made) : quit without asking again
        if hasattr(self, "tray"):
            self.tray.hide()
        QApplication.quit()


# ---------------------------------------------------------- single instance

# Lock socket in the runtime dir (or /tmp as fallback). A crash can
# leave the file behind : acquisition then probes the socket and
# removes it if nobody answers (see acquire_instance_lock).
_sock_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
INSTANCE_SOCKET = os.path.join(_sock_dir, "basalt-o-matic.sock")


def acquire_instance_lock() -> QLocalServer | None:
    """Tries to become the single instance : listens for repeated launches.

    Returns the listening server if the lock is acquired ; None if another
    live instance already holds it (a second launch will quit and the
    in-place instance will show its window).
    """
    server = QLocalServer()
    if server.listen(INSTANCE_SOCKET):
        return server
    # listen refused : live instance, or residual file from a crash ?
    probe = QLocalSocket()
    probe.connectToServer(INSTANCE_SOCKET)
    if probe.waitForConnected(500):
        probe.disconnectFromServer()
        return None                          # a live instance answers
    QLocalServer.removeServer(INSTANCE_SOCKET)   # residual file → removed
    return server if server.listen(INSTANCE_SOCKET) else None


def _relaunch_command() -> list[str]:
    """App relaunch command (script mode or frozen binary/AppImage)."""
    if getattr(sys, "frozen", False):
        # AppImage : relaunch the .AppImage file (the runtime remounts it) ;
        # fallback to the current executable
        return [os.environ.get("APPIMAGE") or sys.executable]
    main_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
    return [sys.executable, main_py]


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("basalt-o-matic")

    # single instance : a second launch quietly quits and
    # the in-place instance shows its window in the foreground
    server = acquire_instance_lock()
    if server is None:
        sys.exit(0)

    i18n.load_language()

    win = MainWindow()

    def on_relaunch():
        """Second launch detected : shows the window in the foreground."""
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is not None:
                conn.deleteLater()
        win._show_window()
    server.newConnection.connect(on_relaunch)

    minimized = "--minimized" in sys.argv
    autostart_basalt = "--autostart-basalt" in sys.argv
    if not minimized:
        win.show()
    else:
        # started by KDE autostart : minimized to tray
        win.hide()
    # starts basalt if the option is enabled (at every app start),
    # or if the "also basalt" restart was requested (the previous
    # instance just stopped it)
    if autostart_basalt or win.app_cfg.autostart_basalt:
        QTimer.singleShot(1000, win.autostart_services)
    # first use : no basalt config -> wizard
    if not os.path.exists(win.app_cfg.basalt.config_file):
        win.launch_install_wizard()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()