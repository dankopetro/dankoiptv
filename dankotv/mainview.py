"""Vista principal Danko TV: video embebido + canales, layout declarativo."""
import os
import logging
import threading
import time
from PyQt6.QtCore import Qt, QEvent, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QCursor, QGuiApplication, QIcon, QKeySequence, QShortcut, QPixmap
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QListWidget,
    QLineEdit, QPushButton, QLabel, QSplitter, QFrame, QComboBox,
    QStatusBar, QMenuBar, QListWidgetItem, QMessageBox, QSlider,
    QMenu, QApplication,
)

from . import config as cfg
from . import engine
from . import layout as L
from . import skins
from .home import NewListDialog, load_spec, _Bridge
from .player import SeamlessPlayer

log = logging.getLogger("dankotv.mainview")

DISPLAY_LIMIT = 2000
FS_LIST_WIDTH = 360
FS_OPACITY = 0.75
FS_CURSOR_SECS = 1.0
FS_FLAGS = (
    Qt.WindowType.CustomizeWindowHint
    | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.X11BypassWindowManagerHint
)
FS_FLAGS_INPUT = FS_FLAGS | Qt.WindowType.Popup


class VideoFrame(QFrame):
    def __init__(self, win):
        super().__init__()
        self._win = win
        self.setObjectName("videoFrame")
        self.setStyleSheet("background-color: black;")
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)

    def mouseDoubleClickEvent(self, ev):
        try:
            self._win.toggle_fullscreen()
        except Exception:
            pass
        super().mouseDoubleClickEvent(ev)


class MainWindow(QMainWindow):
    back_home = pyqtSignal()

    def __init__(self, entry=None, channels=None, groups=None, version=""):
        super().__init__()
        self.entry = entry or {}
        self.channels = channels or []
        self.filtered = []
        self._ver = version
        self._cfg = cfg.load_settings()
        # Buffer de rebobinado: minutos de vivo que mpv retiene en memoria.
        try:
            self._buffer_mins = max(0, int(self._cfg.get("buffer_mins", 0)))
        except Exception:
            self._buffer_mins = 0
        self._cache_secs = max(45, self._buffer_mins * 60)
        self.player = None
        self._rec = None  # (proc, ts_path, mp4_path, title) o None (ffmpeg directo/VOD)
        self._rec_start_wall = 0.0  # time.time() del play que originó la grabación
        self._play_wall = 0.0       # idem para el play actual (base del rebase)
        self._buf_rec_start = None  # marca de buffer (s absolutos) o None
        self._buf_rec_pending = False  # esperando que el buffer esté listo
        self._rec_delay = 0.0  # retraso medido al arrancar grabación (s)
        self._buffer = None  # LiveBuffer o None
        self._playing_live = True
        self._playing_idx = -1
        self._playing_url = ""
        self._playing_title = ""
        self._rec_since_save = False  # True tras "Guardar últimos X min"
        self._apply_window_chrome()
        icon_path = os.path.join(os.path.dirname(__file__), "assets", "dankotv.svg")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self._build_ui()
        self.setStatusBar(QStatusBar())
        self.set_list(self.entry, self.channels, groups or [])

    def _apply_window_flags(self):
        """Decoración clásica X11: minimizar, maximizar y cerrar."""
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setMaximumSize(16777215, 16777215)

    def _apply_window_chrome(self):
        self._apply_window_flags()
        w, h = 960, 540
        screen = QGuiApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            w = min(w, max(640, avail.width() - 80))
            h = min(h, max(400, avail.height() - 80))
            self.resize(w, h)
            self.move(
                avail.x() + (avail.width() - w) // 2,
                avail.y() + (avail.height() - h) // 2,
            )
        else:
            self.resize(w, h)

    def set_list(self, entry, channels, groups):
        """Carga una lista en la vista principal."""
        self.entry = entry or {}
        self.channels = channels or []
        name = self.entry.get("name", "")
        self.setWindowTitle(f"Danko TV {self._ver} — {name}" if name else f"Danko TV {self._ver} — Sin lista")
        self._set_groups(groups or [])
        self.filter_channels()
        if self.channels:
            note = f"Lista '{name}': {len(self.channels)} canales"
            if self.entry.get("_offline"):
                note += f" — {self.entry.get('_offline')}"
            self.statusBar().showMessage(note, 8000)
        self._refresh_fav_btn()

    # --- UI construida desde layout.py ---
    def _build_ui(self):
        self._fullscreen = False
        self._fs_locked = False
        self._fs_geom = None
        self._fs_was_max = False
        self._fs_splitter = None
        self._fs_cursor_until = 0.0
        self._fs_last_cursor = None
        mb = QMenuBar(self)
        self.menubar = mb
        self.setMenuBar(mb)
        for menu_name, items in L.MENUS.items():
            m = mb.addMenu(menu_name)
            for it in items:
                sub = it.get("submenu")
                if sub:
                    sm = m.addMenu(it["label"])
                    self._fill_choice_menu(sm, sub)
                    continue
                act = QAction(it["label"], self)
                act.setToolTip(it.get("tip", ""))
                if it.get("id") == "quit":
                    act.setShortcut(QKeySequence("Ctrl+Q"))
                slot = getattr(self, it["slot"], None)
                if slot:
                    act.triggered.connect(slot)
                m.addAction(act)

        central = QWidget(self)
        self.setCentralWidget(central)
        main = QHBoxLayout(central)
        main.setContentsMargins(8, 8, 8, 8)
        self._main_layout = main
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter = splitter
        main.addWidget(splitter)

        side = QWidget()
        self.sidebar = side
        sl = QVBoxLayout(side)
        self.search = QLineEdit()
        self.search.setPlaceholderText("🔎 Buscar canal...")
        self.search.textChanged.connect(self.filter_channels)
        sl.addWidget(self.search)
        self.group_search = QLineEdit()
        self.group_search.setPlaceholderText("🔎 Buscar categoría...")
        self.group_search.textChanged.connect(self.filter_groups)
        sl.addWidget(self.group_search)
        self.group_combo = QComboBox()
        self.group_combo.currentTextChanged.connect(self.filter_channels)
        sl.addWidget(self.group_combo)
        self.channel_list = QListWidget()
        self.channel_list.itemClicked.connect(self.on_select)
        self.channel_list.itemDoubleClicked.connect(self.on_select)
        self.channel_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.channel_list.customContextMenuRequested.connect(self._channel_menu)
        sl.addWidget(self.channel_list, stretch=1)
        splitter.addWidget(side)

        right = QWidget()
        self._right = right
        rl = QVBoxLayout(right)
        self._right_layout = rl
        rl.setContentsMargins(0, 0, 0, 0)
        self.video_frame = VideoFrame(self)
        rl.addWidget(self.video_frame, stretch=1)

        # Contador de grabación (overlay rojo, solo UI, no se graba en el video)
        self._rec_label = QLabel("GRABANDO", self)
        self._rec_label.setStyleSheet(
            "background-color: rgba(255, 255, 255, 210); color: #c00000; "
            "font-weight: bold; font-size: 16px; padding: 8px 16px; "
            "border-radius: 8px; border: 2px solid #c00000;"
        )
        self._rec_label.hide()
        self._rec_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._rec_label.setMinimumSize(240, 44)
        self._rec_label.move(12, 12)
        self._rec_timer = QTimer(self)
        self._rec_timer.timeout.connect(self._update_rec_label)
        self._rec_seconds = 0

        self.now_label = QLabel("Sin reproducción")
        self.now_label.setObjectName("muted")
        rl.addWidget(self.now_label)
        self.epg_label = QLabel("")
        self.epg_label.setObjectName("muted")
        self.epg_label.setWordWrap(True)
        rl.addWidget(self.epg_label)

        self.toolbar = QWidget()
        bar = QHBoxLayout(self.toolbar)
        bar.setContentsMargins(0, 0, 0, 0)
        for it in L.TOOLBAR:
            b = QPushButton(it["label"])
            b.setToolTip(it.get("tip", ""))
            slot = getattr(self, it["slot"], None)
            if slot:
                b.clicked.connect(slot)
            bar.addWidget(b)
        bar.addStretch()
        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 200)
        self.vol.setValue(100)
        self.vol.setFixedWidth(120)
        self.vol.valueChanged.connect(self._on_volume)
        bar.addWidget(QLabel("🔊"))
        bar.addWidget(self.vol)
        self.fav_btn = QPushButton("☆")
        self.fav_btn.setObjectName("favBtn")
        self.fav_btn.setCheckable(True)
        self.fav_btn.setToolTip("Favorito (F)")
        self.fav_btn.clicked.connect(self.toggle_favorite)
        bar.addWidget(self.fav_btn)
        rl.addWidget(self.toolbar)
        splitter.addWidget(right)
        splitter.setSizes([280, 680])
        self._init_fs_shells()
        self._esc_shortcut = QShortcut(QKeySequence("Esc"), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._esc_shortcut.setEnabled(False)
        self._esc_shortcut.activated.connect(self._on_escape)

    # --- slots del layout declarativo ---
    def toggle_play(self):
        if not self.player:
            return
        try:
            paused = self.player.mpv.pause
            self.player.mpv.pause = not paused
        except Exception:
            pass

    def stop(self):
        if self.player:
            try:
                self.player.stop()
            except Exception:
                pass
            self.now_label.setText("Sin reproducción")

    def prev_channel(self):
        self._step(-1)

    def next_channel(self):
        self._step(1)

    def _step(self, d):
        if not self.filtered:
            return
        idx = (self._playing_idx + d) % len(self.filtered)
        item = self.channel_list.item(min(idx, self.channel_list.count() - 1))
        if item:
            self.channel_list.setCurrentItem(item)
            self.on_select(item)

    def toggle_record(self):
        """⏺ / R: graba exacto desde el click (buffer) o ffmpeg directo (VOD).

        En vivo usa el LiveBuffer que ya está corriendo: marca inicio/fin al
        tocar ⏺ y recorta ese rango, así la duración del archivo = duración
        del contador. Si el buffer no está listo, espera, informa el retraso
        y compensa el final.
        """
        try:
            from . import record as recmod
        except Exception as e:
            QMessageBox.warning(self, "Grabar", f"No se pudo iniciar:\n{e}")
            return

        # --- detener grabación activa ---
        if self._buf_rec_pending:
            self._buf_rec_pending = False
            self._rec_timer.stop()
            self._rec_label.hide()
            if self._buffer_mins <= 0 and self._buffer:
                try:
                    self._buffer.stop()
                except Exception:
                    pass
                self._buffer = None
            self.statusBar().showMessage("Grabación cancelada", 4000)
            return
        if self._buf_rec_start is not None:
            self._stop_buf_recording()
            return
        if self._rec:
            self._stop_direct_recording()
            return

        if not self._playing_url:
            QMessageBox.warning(self, "Grabar", "Primero elegí un canal.")
            return

        if self._playing_live:
            self._start_buf_recording(recmod)
        else:
            self._start_direct_recording(recmod)

    def _start_buf_recording(self, recmod):
        """Grabación en vivo desde el buffer: marca exacta al click."""
        # Cartel inmediato
        self._rec_delay = 0.0
        self._rec_seconds = 0
        self._rec_label.setText("GRABANDO 0s")
        self._rec_label.adjustSize()
        self._rec_label.move(self.width() - self._rec_label.width() - 12, 12)
        self._rec_label.show()
        self._rec_label.raise_()

        buf = self._buffer
        if buf and buf.ready():
            self._buf_rec_start = buf.mark()
            buf.recording = True
            self._rec_timer.start(1000)
            self.statusBar().showMessage(
                f"⏺ Grabando {self._playing_title}... (⏺ para detener)", 10000)
            return

        # Buffer no listo: arrancarlo/esperarlo y medir retraso real
        self._buf_rec_pending = True
        self._rec_label.setText("GRABANDO… preparando")
        self._rec_label.adjustSize()
        bridge = _Bridge(self._on_buf_record_ready, self)

        def work():
            try:
                b = self._ensure_live_buffer(recmod)
                ok, delay = b.wait_ready(timeout=15.0, min_secs=0.5)
                if not ok:
                    bridge.done.emit((False, "El buffer no pudo arrancar."))
                    return
                bridge.done.emit((True, (b.mark(), delay)))
            except Exception as e:
                bridge.done.emit((False, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _on_buf_record_ready(self, ok, result):
        if not self._buf_rec_pending:
            return  # cancelado por el usuario
        self._buf_rec_pending = False
        if not ok:
            self._rec_timer.stop()
            self._rec_label.hide()
            self._buf_rec_start = None
            err = result if isinstance(result, str) else str(result)
            QMessageBox.warning(self, "Grabar", f"No se pudo grabar:\n{err}")
            return
        mark, delay = result
        self._rec_delay = float(delay or 0.0)
        self._buf_rec_start = float(mark)
        if self._buffer:
            self._buffer.recording = True
        self._rec_seconds = 0
        self._update_rec_label()
        self._rec_timer.start(1000)
        msg = f"⏺ Grabando {self._playing_title}..."
        if self._rec_delay >= 0.5:
            msg += f" (empezó {self._rec_delay:.1f}s tarde; contador desde grabación real)"
        self.statusBar().showMessage(msg, 12000)

    def _stop_buf_recording(self):
        from . import record as recmod
        buf = self._buffer
        start_mark = self._buf_rec_start
        self._buf_rec_start = None
        self._rec_timer.stop()
        self._rec_label.hide()
        if buf:
            buf.recording = False
        if not buf or start_mark is None:
            self.statusBar().showMessage("Grabación cancelada (sin buffer)", 6000)
            return
        end_mark = buf.mark()
        comp = -3.2  # compensación interna vivo/mpv (alineación observada)
        out = os.path.join(recmod.rec_dir(),
                           f"{time.strftime('%Y%m%d_%H%M%S')}_{recmod.safe_name(self._playing_title or 'canal')}.mp4")
        secs = max(0, int(round(end_mark - start_mark)))
        msg = f"Convirtiendo a MP4 ({secs}s)"
        if self._rec_delay >= 0.5:
            msg += f" — empezó {self._rec_delay:.1f}s tarde"
        msg += "..."
        self.statusBar().showMessage(msg, 15000)
        bridge = _Bridge(self._on_rec_done, self)

        def work():
            try:
                final = buf.cut_between(start_mark, end_mark, out, offset_s=comp)
                # Si el buffer era temporal (manual desactivado), soltar conexión.
                if self._buffer_mins <= 0 and self._buffer is buf and self._buf_rec_start is None:
                    try:
                        buf.stop()
                        if self._buffer is buf:
                            self._buffer = None
                    except Exception:
                        pass
                bridge.done.emit((final, ""))
            except Exception as e:
                if self._buffer_mins <= 0 and self._buffer is buf and self._buf_rec_start is None:
                    try:
                        buf.stop()
                        if self._buffer is buf:
                            self._buffer = None
                    except Exception:
                        pass
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _start_direct_recording(self, recmod):
        """Grabación directa ffmpeg (VOD/archivo, sin buffer de vivo)."""
        self._rec_seconds = 0
        self._rec_label.setText("GRABANDO 0s")
        self._rec_label.adjustSize()
        self._rec_label.move(self.width() - self._rec_label.width() - 12, 12)
        self._rec_label.show()
        self._rec_label.raise_()
        bridge = _Bridge(self._on_rec_started, self)

        def work():
            try:
                proc, ts_path, mp4_path = recmod.start(
                    self._playing_url, self._playing_title or "canal",
                    live=self._playing_live)
                bridge.done.emit((True, (proc, ts_path, mp4_path)))
            except Exception as e:
                bridge.done.emit((False, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _stop_direct_recording(self):
        from . import record as recmod
        proc, ts_path, mp4_path, title = self._rec
        self._rec = None
        self._rec_timer.stop()
        self._rec_label.hide()
        self.statusBar().showMessage("Convirtiendo a MP4...", 10000)
        bridge = _Bridge(self._on_rec_done, self)

        def work():
            try:
                final = recmod.stop(proc, ts_path, mp4_path)
                bridge.done.emit((final, ""))
            except Exception as e:
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _on_rec_started(self, ok, result):
        if not ok:
            self._rec_timer.stop()
            self._rec_label.hide()
            err = result if isinstance(result, str) else str(result)
            QMessageBox.warning(self, "Grabar", f"No se pudo grabar:\n{err}")
            return
        proc, ts_path, mp4_path = result
        self._rec = (proc, ts_path, mp4_path, self._playing_title)
        self._rec_timer.start(1000)
        self.statusBar().showMessage(
            f"⏺ Grabando {self._playing_title}... (⏺ para detener)", 10000)

    def _ensure_live_buffer(self, recmod=None):
        """Devuelve un LiveBuffer activo; lo crea si hace falta (on-demand)."""
        if self._buffer and self._buffer.is_active():
            return self._buffer
        if self._buffer:
            try:
                self._buffer.stop()
            except Exception:
                pass
            self._buffer = None
        if recmod is None:
            from . import record as recmod
        mins = self._buffer_mins if self._buffer_mins > 0 else 10
        self._buffer = recmod.LiveBuffer(
            self._playing_url, self._playing_title or "canal",
            max_minutes=max(5, int(mins)))
        self._buffer.start()
        return self._buffer

    def save_last(self, minutes=None):
        """⏪ Guardar últimos X min: recorta del buffer (lo ya mirado) y lo
        guarda como .mp4 en rec_dir(). Requiere el buffer del vivo activo."""
        if not self._buffer or not self._buffer.is_active():
            QMessageBox.warning(self, "Guardar últimos",
                                "Activá el buffer del vivo (Opciones > Buffer) "
                                "antes de guardar.")
            return
        try:
            from . import record as recmod
        except Exception as e:
            QMessageBox.warning(self, "Guardar últimos", f"No se pudo iniciar:\n{e}")
            return
        mins = int(minutes) if minutes else self._buffer_mins
        out = os.path.join(recmod.rec_dir(),
                           f"{time.strftime('%Y%m%d_%H%M%S')}_{recmod.safe_name(self._playing_title or 'canal')}.mp4")
        self.statusBar().showMessage(
            f"Guardando últimos {mins} min del vivo...", 15000)
        bridge = _Bridge(self._on_rec_done, self)

        def work():
            try:
                final = self._buffer.save_last(mins, out)
                bridge.done.emit((final, ""))
            except Exception as e:
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def save_last_5(self):
        """Menú Ver: atajo a Guardar últimos 5 min."""
        self.save_last(5)

    def save_range_custom(self):
        """⏪ Guardar rango: desde segundo A hasta segundo B del buffer
        (0 = inicio del buffer, dur = ahora). Muestra la duración total
        para que elijas exactamente (ej. 4380 a 4440 = 73:00 a 73:10)."""
        if not self._buffer or not self._buffer.is_active():
            QMessageBox.warning(self, "Guardar rango",
                                "Activá el buffer del vivo (Opciones > Buffer) "
                                "antes de guardar.")
            return
        dur = self._buffer.duration()
        if dur <= 0:
            QMessageBox.warning(self, "Guardar rango", "Buffer vacío todavía.")
            return
        max_s = int(dur)
        min_s = f"{max_s // 60}:{max_s % 60:02d}"
        from PyQt6.QtWidgets import QInputDialog
        desde, ok1 = QInputDialog.getInt(
            self, "Guardar rango",
            f"Buffer: {min_s} total. Desde qué segundo (0-{max_s}):",
            value=max(0, max_s - 600), min=0, max=max_s)
        if not ok1:
            return
        hasta, ok2 = QInputDialog.getInt(
            self, "Guardar rango",
            f"Hasta qué segundo ({desde + 1}-{max_s}, o {max_s} = ahora):",
            value=max_s, min=desde + 1, max=max_s)
        if not ok2:
            return
        try:
            from . import record as recmod
        except Exception as e:
            QMessageBox.warning(self, "Guardar rango", f"No se pudo iniciar:\n{e}")
            return
        out = os.path.join(recmod.rec_dir(),
                           f"{time.strftime('%Y%m%d_%H%M%S')}_{recmod.safe_name(self._playing_title or 'canal')}.mp4")
        # Congelo la duración para que el corte no se desplace.
        dur = self._buffer.duration()
        start_s = max(0.0, min(float(desde), dur))
        end_s = max(start_s, min(float(hasta), dur))
        self.statusBar().showMessage(
            f"Guardando segundo {desde} a {hasta} del buffer...", 15000)
        bridge = _Bridge(self._on_rec_done, self)

        def work():
            try:
                final = self._buffer.save_range_abs(start_s, end_s, out)
                bridge.done.emit((final, ""))
            except Exception as e:
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _on_rec_done(self, final, err):
        if final:
            self.statusBar().showMessage(f"Grabado: {final}", 10000)
        else:
            QMessageBox.warning(self, "Grabar", f"Fallo al guardar:\n{err}")

    def _stop_rec_silent(self, notice=True):
        if self._buf_rec_pending:
            self._buf_rec_pending = False
            try:
                self._rec_timer.stop()
                self._rec_label.hide()
            except Exception:
                pass
            return
        if self._buf_rec_start is not None:
            try:
                from . import record as recmod
                buf = self._buffer
                start_mark = self._buf_rec_start
                end_mark = buf.mark() if buf else start_mark
                self._buf_rec_start = None
                self._rec_timer.stop()
                self._rec_label.hide()
                if buf:
                    buf.recording = False
                comp = -3.2  # compensación interna vivo/mpv
                out = os.path.join(recmod.rec_dir(),
                                   f"{time.strftime('%Y%m%d_%H%M%S')}_{recmod.safe_name(self._playing_title or 'canal')}.mp4")
                final = buf.cut_between(start_mark, end_mark, out, offset_s=comp) if buf else None
                if notice and final:
                    self.statusBar().showMessage(f"Grabación detenida: {final}", 8000)
            except Exception:
                self._buf_rec_start = None
                try:
                    self._rec_timer.stop()
                    self._rec_label.hide()
                except Exception:
                    pass
            return
        if not self._rec:
            return
        try:
            from . import record as recmod

            proc, ts_path, mp4_path, title = self._rec
            self._rec = None
            self._rec_timer.stop()
            self._rec_label.hide()
            final = recmod.stop(proc, ts_path, mp4_path)
            if notice:
                self.statusBar().showMessage(f"Grabación detenida: {final}", 8000)
        except Exception:
            pass

    # --- time-shift: rebobinar el vivo + atajos de buffer ---
    def rewind(self):
        """Tecla , : atrasar 60s dentro del buffer del vivo."""
        if self.player and self._playing_live:
            self.player.seek_relative(-60)

    def forward(self):
        """Tecla . : adelantar 60s (volver al vivo)."""
        if self.player and self._playing_live:
            self.player.seek_relative(60)

    def go_live(self):
        """Volver al borde del vivo (salta todo lo rebobinado)."""
        if self.player and self._playing_live:
            self.player.seek_relative(3600)

    def _update_rec_label(self):
        if self._buf_rec_start is not None and self._buffer:
            self._rec_seconds = max(0, int(self._buffer.elapsed() - self._buf_rec_start))
        else:
            self._rec_seconds += 1
        self._rec_label.setText(f"GRABANDO {self._rec_seconds}s")
        self._rec_label.adjustSize()
        self._rec_label.move(self.width() - self._rec_label.width() - 12, 12)
        self._rec_label.raise_()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self._rec_label and self._rec_label.isVisible():
            self._rec_label.move(self.width() - self._rec_label.width() - 12, 12)

    def set_buffer(self, mins):
        """Menú Opciones: buffer del vivo manual (0 = desactivado, mín 5 min)."""
        try:
            mins = int(mins)
        except Exception:
            return
        self._buffer_mins = 0 if mins <= 0 else max(5, mins)
        self._cfg["buffer_mins"] = self._buffer_mins
        cfg.save_settings({"buffer_mins": self._buffer_mins})
        if self._buffer:
            self._buffer.stop()
            self._buffer = None
        if self._buffer_mins > 0 and self._playing_live and self._playing_url:
            from . import record as recmod
            self._buffer = recmod.LiveBuffer(
                self._playing_url, self._playing_title or "canal",
                max_minutes=self._buffer_mins)
            self._buffer.start()
            self.statusBar().showMessage(
                f"Buffer del vivo: {self._buffer_mins} min", 6000)
        else:
            self.statusBar().showMessage("Buffer del vivo desactivado", 6000)

    def _on_player_pos(self, pos):
        """Tira de posición: 'AHORA 1:23:45' o 'EN VIVO' si está al borde."""
        if not self.player or pos < 0:
            return
        try:
            dur = self.player.duration
        except Exception:
            dur = 0.0
        if self._playing_live:
            # Al borde si a menos de 75s del final (el vivo real "no tiene
            # final": duration ~ último PTS; con buffer chico siempre cerca).
            if dur > 0 and (dur - pos) <= 75:
                if self._rec:
                    self.now_label.setText(
                        f"🔴 {self._playing_title} — EN VIVO  ·  AHORA {int(round(pos))}s")
                else:
                    self.now_label.setText(
                        f"▶ {self._playing_title} — EN VIVO")
            else:
                self.now_label.setText(
                    f"⏪ {self._playing_title} — AHORA {int(round(pos))}s / {int(round(dur))}s")
        # (VOD: la posición la maneja la OSD de mpv; no tocamos la etiqueta)

    def _on_cache_pause(self, paused):
        """Aviso cuando mpv se pausa por falta de datos (rebobinado/carga)."""
        if paused:
            self.statusBar().showMessage("⏸ Cargando…", 3000)

    def screenshot(self):
        if self.player:
            try:
                self.player.mpv.command("screenshot")
                self.statusBar().showMessage("Captura guardada", 3000)
            except Exception as e:
                self.statusBar().showMessage(f"Captura fallo: {e}", 3000)

    def toggle_mute(self):
        if self.player:
            try:
                self.player.mpv.mute = not self.player.mpv.mute
            except Exception:
                pass

    def toggle_fullscreen(self):
        """Pantalla completa de monitor: ⛶, doble clic, F11 o Esc."""
        if self._fs_locked:
            return
        if self._fullscreen:
            self._leave_fullscreen()
        else:
            self._enter_fullscreen()

    def go_home(self):
        if self._fullscreen:
            self.toggle_fullscreen()
        self.back_home.emit()

    def add_list(self):
        """Pequeño menú para llenar la lista IPTV (nombre + URL/Xtream)."""
        dlg = NewListDialog(self)
        if not dlg.exec():
            return
        spec = dlg._spec
        self.statusBar().showMessage(f"Descargando '{spec['name']}'...")
        self.setEnabled(False)

        def done(ok, ch, gr, err, epg=""):
            self.setEnabled(True)
            if not ok or not ch:
                from . import store as _store

                ch, gr, _saved = _store.load_snapshot(spec.get("name", ""))
                if not ch:
                    QMessageBox.warning(self, "Error",
                                        f"No se pudo cargar la lista.\n{engine.classify_error(err)}")
                    self.statusBar().showMessage("Sin lista — usa Listas > Nueva lista", 6000)
                    return
            entry = dict(spec)
            entry["channels"] = len(ch)
            entry["groups"] = len(gr)
            if epg:
                entry["epg_url"] = epg
            cfg.upsert_list(entry)
            self.set_list(entry, ch, gr)

        load_spec(spec, self, done)

    def edit_list(self):
        if not self.entry.get("name"):
            self.add_list()
            return
        dlg = NewListDialog(self, self.entry)
        if not dlg.exec():
            return
        spec = dlg._spec
        old = dlg._old_name
        conn_keys = ("type", "url", "host", "user", "pass")
        conn_changed = any(spec.get(k) != self.entry.get(k) for k in conn_keys)
        merged = dict(self.entry)
        merged.update(spec)
        cfg.upsert_list(merged, old_name=old)
        if old and old != merged.get("name"):
            try:
                from . import store as _store

                _store.rename_snapshot(old, merged.get("name"))
            except Exception:
                pass
        self.entry = merged
        self.setWindowTitle(f"Danko TV {self._ver} — {merged.get('name')}")
        self.statusBar().showMessage(f"Lista '{merged.get('name')}' actualizada", 4000)
        if conn_changed:
            self.reload_list()

    def quit_app(self):
        QApplication.instance().quit()

    def reload_list(self):
        if not self.entry.get("name") or not self.entry.get("type"):
            self.add_list()
            return
        spec = {k: self.entry[k] for k in ("name", "type", "url", "host", "user", "pass") if k in self.entry}
        self.statusBar().showMessage("Recargando lista...")
        self.setEnabled(False)

        def on_done(ok, ch, gr, err, epg=""):
            self.setEnabled(True)
            if not ok or not ch:
                from . import store as _store

                sch, sgr, _saved = _store.load_snapshot(spec.get("name", ""))
                if sch:
                    self.channels = sch
                    entry = dict(self.entry)
                    entry["channels"] = len(sch)
                    entry["groups"] = len(sgr)
                    cfg.upsert_list(entry)
                    self._set_groups(sgr)
                    self.filter_channels()
                    self.statusBar().showMessage(
                        f"Recarga falló ({err}); mostrando copia guardada "
                        f"({len(sch)} canales)", 8000)
                else:
                    QMessageBox.warning(self, "Recargar",
                                        f"Fallo al recargar.\n{engine.classify_error(err)}")
                return
            self.channels = ch
            entry = dict(self.entry)
            entry["channels"] = len(ch)
            entry["groups"] = len(gr)
            if epg:
                entry["epg_url"] = epg
            cfg.upsert_list(entry)
            self._set_groups(gr)
            self.filter_channels()
            self.statusBar().showMessage(f"Recarga exitosa: {len(ch)} canales", 5000)

        bridge = _Bridge(on_done, self)

        def work():
            try:
                epg = ""
                if spec["type"] == "m3u":
                    ch, gr, epg = engine.load_m3u(spec["url"])
                else:
                    ch, gr = engine.load_xtream(spec["host"], spec["user"], spec["pass"])
                if ch:
                    from . import store as _store

                    _store.save_snapshot(spec.get("name", ""), ch)
                bridge.done.emit((True, ch, gr, "", epg))
            except Exception as e:
                bridge.done.emit((False, [], [], str(e), ""))

        threading.Thread(target=work, daemon=True).start()

    def _fill_choice_menu(self, menu, kind):
        grp = QActionGroup(self)
        grp.setExclusive(True)
        if kind == "skins":
            names = skins.SKIN_NAMES
            cur = self._cfg.get("skin", skins.DEFAULT_SKIN)
            self._skin_acts = []
            for name in names:
                act = QAction(name, self)
                act.setCheckable(True)
                act.setChecked(name == cur)
                act.triggered.connect(lambda _=False, n=name: self._apply_skin(n, self._cfg.get("font_family")))
                grp.addAction(act)
                menu.addAction(act)
                self._skin_acts.append(act)
        elif kind == "fonts":
            names = skins.available_fonts()
            cur = self._cfg.get("font_family", skins.DEFAULT_FONT)
            self._font_acts = []
            for name in names:
                act = QAction(name, self)
                act.setCheckable(True)
                act.setChecked(name == cur)
                act.triggered.connect(lambda _=False, n=name: self._apply_skin(self._cfg.get("skin"), n))
                grp.addAction(act)
                menu.addAction(act)
                self._font_acts.append(act)
        elif kind == "buffer":
            cur = self._buffer_mins
            self._buffer_acts = []
            for mins in (5, 15, 30, 60, 90, 0):
                label = "Desactivado" if mins == 0 else f"{mins} min"
                act = QAction(label, self)
                act.setCheckable(True)
                act.setChecked(mins == cur)
                act.triggered.connect(lambda _=False, m=mins: self._on_buffer_menu(m))
                grp.addAction(act)
                menu.addAction(act)
                self._buffer_acts.append(act)

    def _on_buffer_menu(self, mins):
        self.set_buffer(mins)
        for act, m in zip(self._buffer_acts, (5, 15, 30, 60, 90, 0)):
            act.setChecked(m == mins)

    def cycle_skin(self):
        names = skins.SKIN_NAMES
        cur = self._cfg.get("skin", skins.DEFAULT_SKIN)
        nxt = names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]
        self._apply_skin(nxt, self._cfg.get("font_family"))

    def cycle_font(self):
        fams = skins.available_fonts()
        cur = self._cfg.get("font_family", skins.DEFAULT_FONT)
        nxt = fams[(fams.index(cur) + 1) % len(fams)] if cur in fams else fams[0]
        self._apply_skin(self._cfg.get("skin"), nxt)

    def _apply_skin(self, skin, font):
        from PyQt6.QtWidgets import QApplication

        skin, fam = skins.apply_look(QApplication.instance(), skin, font)
        cfg.save_settings({"skin": skin, "font_family": fam})
        self._cfg["skin"] = skin
        self._cfg["font_family"] = fam
        for act in getattr(self, "_skin_acts", []):
            act.setChecked(act.text() == skin)
        for act in getattr(self, "_font_acts", []):
            act.setChecked(act.text() == fam)
        self.statusBar().showMessage(f"Tema {skin} · {fam}", 3000)

    def about(self):
        QMessageBox.about(self, "Danko TV", f"<b>Danko TV {self._ver}</b><br>Reproductor IPTV con reconexión seamless.")

    # --- Opciones > carpetas ---
    def pick_rec_dir(self):
        """Elige dónde guardar las grabaciones (Opciones > Carpeta…)."""
        from PyQt6.QtWidgets import QFileDialog

        cur = os.path.expanduser(self._cfg.get("rec_dir") or "~/Videos/DankoTV")
        d = QFileDialog.getExistingDirectory(self, "Carpeta de grabaciones", cur)
        if not d:
            return
        cfg.save_settings({"rec_dir": d})
        self._cfg["rec_dir"] = d
        self.statusBar().showMessage(f"Grabaciones en: {d}", 5000)

    def export_lists(self):
        """Copia listas + canales + favoritos a una carpeta elegida."""
        import shutil
        import time as _time
        from PyQt6.QtWidgets import QFileDialog

        d = QFileDialog.getExistingDirectory(self, "Exportar listas a…")
        if not d:
            return
        stamp = _time.strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(d, f"dankotv_listas_{stamp}")
        try:
            os.makedirs(dest, exist_ok=True)
            n = 0
            for f in ("lists.json", "channels.db", "settings.json"):
                src = os.path.join(cfg.CONFIG_DIR, f)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(dest, f))
                    n += 1
            if not n:
                raise FileNotFoundError("No hay listas para exportar")
            n_lists = len(cfg.load_lists())
            self.statusBar().showMessage(
                f"Exportadas {n_lists} listas ({n} archivos) → {dest}", 8000)
        except Exception as e:
            QMessageBox.warning(self, "Exportar listas", f"No se pudo exportar:\n{e}")

    # --- canales ---
    def _set_groups(self, groups):
        self._all_groups = list(groups or [])
        self.filter_groups()

    def filter_groups(self):
        """La cajita filtra los ítems del desplegable (estilo Android)."""
        q = self.group_search.text().lower().strip()
        cur = self.group_combo.currentText()
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItem("Todas")
        self.group_combo.addItem("★ Favoritos")
        for g in self._all_groups:
            if not q or q in g.lower():
                self.group_combo.addItem(g)
        idx = self.group_combo.findText(cur)
        if idx < 0:
            idx = self.group_combo.findText(self._cfg.get("last_group", "Todas"))
        if idx >= 0:
            self.group_combo.setCurrentIndex(idx)
        self.group_combo.blockSignals(False)
        self.filter_channels()

    def _fav_urls(self):
        return set(cfg.favorites_for(self.entry.get("name", "")))

    def _current_group(self):
        """Grupo seleccionado, o "Todas" si el texto a medio escribir no coincide."""
        t = self.group_combo.currentText()
        if self.group_combo.findText(t) < 0:
            return "Todas"
        return t

    def filter_channels(self, *_):
        q = self.search.text().lower().strip()
        out = self.channels
        favs = self._fav_urls()
        if q:
            # Búsqueda general: abarca TODOS los canales (ignora el grupo elegido)
            out = [c for c in out if q in c.get("title", "").lower()]
        else:
            grp = self._current_group()
            if grp == "★ Favoritos":
                out = [c for c in out if c.get("url") in favs]
            elif grp and grp != "Todas":
                out = [c for c in out if c.get("group") == grp]
        self.filtered = out
        self.channel_list.clear()
        for ch in out[:DISPLAY_LIMIT]:
            star = "★ " if ch.get("url") in favs else ""
            QListWidgetItem(f"{star}{ch.get('title')}", self.channel_list)
        if len(out) > DISPLAY_LIMIT:
            it = QListWidgetItem(f"— y {len(out) - DISPLAY_LIMIT} más (filtra para ver) —")
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        cats = max(0, self.group_combo.count() - 2)
        self.statusBar().showMessage(f"{len(out)}/{len(self.channels)} canales · {cats} categorías", 5000)

    def _channel_at_item(self, item):
        if not item:
            return None
        row = self.channel_list.row(item)
        if row < 0 or row >= len(self.filtered):
            return None
        return self.filtered[row]

    def _channel_menu(self, pos):
        item = self.channel_list.itemAt(pos)
        ch = self._channel_at_item(item)
        if not ch:
            return
        menu = QMenu(self)
        is_fav = ch.get("url") in self._fav_urls()
        act = menu.addAction("Quitar de favoritos" if is_fav else "Agregar a favoritos")
        chosen = menu.exec(self.channel_list.mapToGlobal(pos))
        if chosen == act:
            self._toggle_fav_url(ch.get("url"), ch.get("title"))

    def toggle_favorite(self):
        ch = None
        if self._playing_url:
            for c in self.channels:
                if c.get("url") == self._playing_url:
                    ch = c
                    break
        if not ch:
            item = self.channel_list.currentItem()
            ch = self._channel_at_item(item)
        if not ch:
            self._refresh_fav_btn()
            self.statusBar().showMessage("Reproducí un canal para marcarlo favorito", 3000)
            return
        self._toggle_fav_url(ch.get("url"), ch.get("title"))

    def _toggle_fav_url(self, url, title=""):
        name = self.entry.get("name", "")
        if not name or not url:
            return
        on = cfg.toggle_favorite(name, url)
        self.filter_channels()
        self._refresh_fav_btn()
        self.statusBar().showMessage(
            f"{'★ Favorito' if on else 'Favorito quitado'}: {title}", 3000
        )

    def _refresh_fav_btn(self):
        on = bool(self._playing_url) and self._playing_url in self._fav_urls()
        self.fav_btn.blockSignals(True)
        self.fav_btn.setChecked(on)
        self.fav_btn.setText("★" if on else "☆")
        self.fav_btn.blockSignals(False)

    def play_from_start(self):
        """⏪ Reproduce el programa actual desde su inicio (catchup del proveedor)."""
        ch = None
        try:
            for c in self.filtered:
                if c.get("url") == self._playing_url:
                    ch = c
                    break
        except Exception:
            pass
        if not ch:
            QMessageBox.warning(self, "Desde el inicio", "Primero elegí un canal.")
            return
        self.statusBar().showMessage("Buscando repetición...", 10000)
        bridge = _Bridge(self._on_from_start, self)

        def work():
            try:
                from . import epg as epgmod

                cur, _nxt = epgmod.channel_now_next(self.entry, ch)
                if not cur:
                    bridge.done.emit((("ask", ch), ""))
                    return
                play = epgmod.catchup_url(self.entry, ch, cur.get("start"), cur.get("stop"))
                if not play:
                    bridge.done.emit((None, "Este canal no ofrece repetición (sin catchup)."))
                    return
                bridge.done.emit(((ch, cur, play), ""))
            except Exception as e:
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _from_start_manual(self, ch):
        """Sin EPG: el usuario dice desde cuándo (el catchup solo pide fecha+hora)."""
        import time as _time

        from PyQt6.QtWidgets import QInputDialog

        opts = ["Hace 30 minutos", "Hace 1 hora", "Hace 2 horas",
                "Hace 3 horas", "Hora exacta (HH:MM de hoy)..."]
        pick, ok = QInputDialog.getItem(
            self, "Desde el inicio", "Sin dato de EPG. ¿Desde cuándo pedir la repetición?",
            opts, 1, False)
        if not ok:
            self.statusBar().showMessage("Sin repetición disponible", 5000)
            return
        now = _time.time()
        if pick.startswith("Hace 30"):
            start = now - 1800
        elif pick.startswith("Hace 1"):
            start = now - 3600
        elif pick.startswith("Hace 2"):
            start = now - 7200
        elif pick.startswith("Hace 3"):
            start = now - 10800
        else:
            txt, ok = QInputDialog.getText(self, "Desde el inicio", "Hora de inicio (HH:MM):")
            if not ok or not txt:
                return
            try:
                hh, mm = txt.strip().split(":")
                lt = _time.localtime(now)
                start = _time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                      int(hh), int(mm), 0, 0, 0, -1))
                if start > now:
                    start -= 86400
            except Exception:
                QMessageBox.warning(self, "Desde el inicio", "Hora inválida (usá HH:MM).")
                return
        self.statusBar().showMessage("Buscando repetición...", 10000)
        bridge = _Bridge(self._on_from_start, self)

        def work():
            try:
                from . import epg as epgmod

                play = epgmod.catchup_url(self.entry, ch, int(start), int(now))
                if not play:
                    bridge.done.emit((None, "Este canal no ofrece repetición (sin catchup)."))
                    return
                cur = {"title": "repetición", "start": int(start), "stop": int(now)}
                bridge.done.emit(((ch, cur, play), ""))
            except Exception as e:
                bridge.done.emit((None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _on_from_start(self, found, err):
        if isinstance(found, tuple) and found and found[0] == "ask":
            self._from_start_manual(found[1])
            return
        if not found:
            QMessageBox.warning(self, "Desde el inicio", err or "Sin repetición.")
            self.statusBar().showMessage("Sin repetición disponible", 5000)
            return
        ch, cur, play = found
        try:
            from . import epg as epgmod

            self._stop_rec_silent(notice=False)
            self.player.play(play, is_live=False)
            self._playing_url = play
            self._playing_live = False
            self._playing_title = ch.get("title") or ""
            self.now_label.setText(f"⏪ {ch.get('title')} — {cur.get('title')}")
            self.epg_label.setText(f"Repetición desde las {epgmod.fmt_time(cur.get('start'))} · ⏺ para grabarla")
            self.statusBar().showMessage("Reproduciendo repetición (archivo, se puede grabar)", 8000)
        except Exception as e:
            QMessageBox.warning(self, "Desde el inicio", f"No se pudo reproducir:\n{e}")

    def on_select(self, item):
        row = self.channel_list.row(item)
        if row < 0 or row >= len(self.filtered):
            return
        ch = self.filtered[row]
        if (self._rec or self._buf_rec_start is not None) and (ch.get("url") or "") != self._playing_url:
            self._stop_rec_silent(notice=True)
        self._playing_idx = row
        self._playing_live = True
        self._playing_url = ch.get("url") or ""
        self._playing_title = ch.get("title") or ""
        if not self.player:
            try:
                wid = int(self.video_frame.winId())
                self.player = SeamlessPlayer(wid=wid if wid else None, cache_secs=self._cache_secs)
                self.player.on_double_click = self.toggle_fullscreen
                self.player.on_position = self._on_player_pos
                self.player.on_cache_pause = self._on_cache_pause
            except Exception as e:
                QMessageBox.warning(self, "Video", f"No se pudo iniciar mpv:\n{e}\nsudo apt install libmpv2 mpv")
                return
        self.now_label.setText(f"▶ {ch.get('title')}  [{ch.get('group')}]")
        self.epg_label.setText("")
        self._refresh_fav_btn()
        try:
            self.player.play(ch.get("url"), is_live=True)
            self._play_wall = time.time()
        except Exception as e:
            QMessageBox.warning(self, "Video", f"Error: {e}")
        self._fetch_epg_strip(ch)
        # (Re)arrancar buffer del vivo solo si el usuario lo activó.
        try:
            if self._buffer:
                self._buffer.stop()
                self._buffer = None
            if self._buffer_mins > 0 and self._playing_live and self._playing_url:
                from . import record as recmod
                self._buffer = recmod.LiveBuffer(
                    self._playing_url, self._playing_title or "canal",
                    max_minutes=max(5, int(self._buffer_mins)))
                self._buffer.start()
        except Exception as e:
            log.warning("buffer restart failed: %s", e)

    def _fetch_epg_strip(self, ch):
        """Tira Ahora/Siguiente en hilo (patrón _Bridge: UI siempre en hilo Qt)."""
        url = ch.get("url") or ""
        bridge = _Bridge(self._on_epg_strip, self)

        def work():
            try:
                from . import epg as epgmod

                cur, nxt = epgmod.channel_now_next(self.entry, ch)
                bridge.done.emit((url, cur, nxt))
            except Exception:
                bridge.done.emit((url, None, None))

        threading.Thread(target=work, daemon=True).start()

    def _on_epg_strip(self, url, cur, nxt):
        if url != self._playing_url:
            return  # el usuario ya cambió de canal
        try:
            from . import epg as epgmod

            parts = []
            if cur:
                parts.append(f"AHORA {cur.get('title')} ({epgmod.fmt_time(cur.get('start'))})")
            if nxt:
                parts.append(f"→ {nxt.get('title')} {epgmod.fmt_time(nxt.get('start'))}")
            self.epg_label.setText(" · ".join(parts))
        except Exception:
            pass

    def open_guide(self):
        """Grilla completa de programación (Fase 1: tira + guía con buscadores)."""
        try:
            from .guide import GuideWindow
        except Exception as e:
            QMessageBox.warning(self, "Guía", f"No se pudo abrir la guía:\n{e}")
            return
        cands = list(self.filtered) if getattr(self, "filtered", None) else list(self.channels or [])[:400]
        dlg = GuideWindow(self, self.entry, cands, on_pick=self._guide_pick)
        dlg.show()

    def epg_shift_more(self):
        self._epg_shift(1)

    def epg_shift_less(self):
        self._epg_shift(-1)

    def _epg_shift(self, delta):
        try:
            from . import epg as epgmod

            cur = epgmod.shift_for(self.entry)
            new = max(-12, min(12, cur + delta))
            self.entry["epg_shift"] = new
            cfg.upsert_list(dict(self.entry))
            try:
                ch = self.filtered[self._playing_idx] if 0 <= self._playing_idx < len(self.filtered) else None
            except Exception:
                ch = None
            if ch:
                self._fetch_epg_strip(ch)
            self.statusBar().showMessage(f"Horario EPG de esta lista: {'+' if new >= 0 else ''}{new}h", 5000)
        except Exception:
            pass

    def _guide_pick(self, ch):
        try:
            for i, c in enumerate(self.filtered):
                if c.get("url") == ch.get("url"):
                    item = self.channel_list.item(i)
                    if item:
                        self.channel_list.setCurrentItem(item)
                        self.on_select(item)
                        return
        except Exception:
            pass

    def _on_volume(self, v):
        if self.player:
            try:
                self.player.mpv.volume = v
            except Exception:
                pass

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Escape and self._fullscreen:
            self._on_escape()
            return
        if ev.key() == Qt.Key.Key_F11:
            self.toggle_fullscreen()
            return
        if ev.key() == Qt.Key.Key_Space:
            self.toggle_play()
            return
        if ev.key() == Qt.Key.Key_F and not ev.modifiers():
            self.toggle_favorite()
            return
        if ev.key() == Qt.Key.Key_R and not ev.modifiers():
            self.toggle_record()
            return
        if ev.key() == Qt.Key.Key_Comma and not ev.modifiers():
            self.rewind()
            return
        if ev.key() == Qt.Key.Key_Period and not ev.modifiers():
            self.forward()
            return
        if ev.key() == Qt.Key.Key_B and not ev.modifiers():
            self.save_last_5()
            return
        if ev.key() == Qt.Key.Key_G and not ev.modifiers():
            self.save_range_custom()
            return
        super().keyPressEvent(ev)

    def showEvent(self, event):
        super().showEvent(event)
        cfg.save_settings({"last_list": self.entry.get("name", ""), "last_group": self._current_group()})

    def closeEvent(self, event):
        cfg.save_settings({"last_group": self._current_group()})
        self._stop_rec_silent(notice=False)
        if self._buffer:
            try:
                self._buffer.stop()
            except Exception:
                pass
            self._buffer = None
        if self._fullscreen:
            try:
                self._leave_fullscreen()
            except Exception:
                pass
        for w in (getattr(self, "_fs_list", None), getattr(self, "_fs_bar", None)):
            if w is not None:
                w.hide()
                w.deleteLater()
        if self.player:
            try:
                self.player.stop()
                self.player.terminate()
            except Exception:
                pass
        event.accept()

    # --- pantalla completa ---
    def _make_fs_shell(self, want_keys=False):
        w = QWidget(None)
        w.setWindowFlags(FS_FLAGS_INPUT if want_keys else FS_FLAGS)
        w.setWindowOpacity(FS_OPACITY)
        if not want_keys:
            w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        return w

    def _init_fs_shells(self):
        self._fs_list = self._make_fs_shell(want_keys=True)
        self._fs_bar = self._make_fs_shell(want_keys=False)
        self._fs_timer = QTimer(self)
        self._fs_timer.setInterval(100)
        self._fs_timer.timeout.connect(self._fs_tick)
        self._fs_list.installEventFilter(self)
        self.search.installEventFilter(self)
        self.video_frame.installEventFilter(self)
        self._fs_bar.installEventFilter(self)

    def eventFilter(self, obj, ev):
        if (
            self._fullscreen
            and ev.type() == QEvent.Type.KeyPress
            and ev.key() == Qt.Key.Key_Escape
        ):
            self._on_escape()
            return True
        if self._fullscreen and ev.type() == QEvent.Type.KeyPress:
            k = ev.key()
            if k == Qt.Key.Key_Comma:
                self.rewind()
                return True
            if k == Qt.Key.Key_Period:
                self.forward()
                return True
            if k == Qt.Key.Key_B:
                self.save_last_5()
                return True
            if k == Qt.Key.Key_G:
                self.save_range_custom()
                return True
        return super().eventFilter(obj, ev)

    def _set_osc(self, on):
        if not self.player:
            return
        try:
            self.player.mpv.osc = bool(on)
        except Exception:
            pass

    def _enter_fullscreen(self):
        self._fs_locked = True
        try:
            self._fs_geom = [
                self.geometry().x(),
                self.geometry().y(),
                self.width(),
                self.height(),
            ]
            self._fs_was_max = self.isMaximized()
            self._fs_splitter = self.splitter.sizes()
            self.menubar.hide()
            self.statusBar().hide()
            self.now_label.hide()
            self._main_layout.setContentsMargins(0, 0, 0, 0)
            self.video_frame.setStyleSheet(
                "background-color: black; border: none; border-radius: 0;"
            )
            self._fs_list.layout().addWidget(self.sidebar)
            self._fs_bar.layout().addWidget(self.toolbar)
            self.sidebar.show()
            self.toolbar.show()
            self._fullscreen = True
            self.showFullScreen()
            self.raise_()
            self.activateWindow()
            self._set_osc(False)
            now = time.monotonic()
            self._fs_last_cursor = QCursor.pos()
            self._fs_cursor_until = now + FS_CURSOR_SECS
            self._fs_list.hide()
            self._fs_bar.hide()
            self._fs_timer.start()
            self._esc_shortcut.setEnabled(True)
        finally:
            self._fs_locked = False

    def _leave_fullscreen(self):
        self._fs_locked = True
        try:
            self._fs_timer.stop()
            self._esc_shortcut.setEnabled(False)
            try:
                self.search.clearFocus()
            except Exception:
                pass
            self._fs_list.hide()
            self._fs_bar.hide()
            self.video_frame.unsetCursor()
            self.splitter.insertWidget(0, self.sidebar)
            self._right_layout.addWidget(self.now_label)
            self._right_layout.addWidget(self.toolbar)
            self.sidebar.setMinimumWidth(0)
            self.sidebar.setMaximumWidth(16777215)
            self.sidebar.show()
            self.toolbar.show()
            self.now_label.show()
            self.menubar.show()
            self.statusBar().show()
            self._main_layout.setContentsMargins(8, 8, 8, 8)
            self.video_frame.setStyleSheet("background-color: black;")
            if self._fs_splitter:
                self.splitter.setSizes(self._fs_splitter)
            else:
                self.splitter.setSizes([280, 680])
            self._fullscreen = False
            self._set_osc(True)
            if self._fs_was_max:
                self.showMaximized()
            else:
                self.showNormal()
                if self._fs_geom:
                    self.setGeometry(*self._fs_geom)
        finally:
            self._fs_locked = False

    def _place_fs_list(self):
        g = self.geometry()
        self.sidebar.setFixedWidth(FS_LIST_WIDTH)
        self._fs_list.setWindowFlags(FS_FLAGS_INPUT)
        self._fs_list.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        self._fs_list.setGeometry(g.x(), g.y(), FS_LIST_WIDTH, g.height())
        self._fs_list.show()
        self._fs_list.raise_()
        self._fs_list.activateWindow()

    def _fs_bar_geom(self):
        g = self.geometry()
        self.toolbar.adjustSize()
        hint = self.toolbar.sizeHint()
        w = min(g.width() - 24, max(hint.width() + 24, 520))
        h = max(hint.height() + 16, 56)
        x = g.x() + (g.width() - w) // 2
        y = g.y() + g.height() - h - 40
        return x, y, w, h

    def _place_fs_bar(self):
        x, y, w, h = self._fs_bar_geom()
        self._fs_bar.setGeometry(x, y, w, h)
        self._fs_bar.show()
        self._fs_bar.raise_()

    def _hide_fs_list(self):
        try:
            self.search.clearFocus()
            self.group_combo.clearFocus()
        except Exception:
            pass
        self._fs_list.hide()
        self.activateWindow()

    def _on_escape(self):
        if not self._fullscreen:
            return
        if self._fs_list.isVisible() or self._fs_bar.isVisible() or self.search.hasFocus():
            self._hide_fs_list()
            self._hide_fs_bar()
            return
        self.toggle_fullscreen()

    def _hide_fs_bar(self):
        self._fs_bar.hide()

    def _fs_tick(self):
        if not self._fullscreen:
            return
        pos = QCursor.pos()
        last = self._fs_last_cursor
        if last is None:
            last = pos
            self._fs_last_cursor = pos
        offset = abs(pos.x() - last.x()) + abs(pos.y() - last.y())
        now = time.monotonic()
        if offset > 5:
            self._fs_last_cursor = pos
            self._fs_cursor_until = now + FS_CURSOR_SECS
        geo = self.geometry()
        inside = (
            pos.x() >= geo.x()
            and pos.x() < geo.x() + geo.width()
            and pos.y() >= geo.y()
            and pos.y() < geo.y() + geo.height()
        )
        local = self.mapFromGlobal(pos)
        left_zone = inside and local.x() < FS_LIST_WIDTH + 10
        bx, by, bw, bh = self._fs_bar_geom()
        pad = 16
        bar_zone = (
            pos.x() >= bx - pad
            and pos.x() < bx + bw + pad
            and pos.y() >= by - pad
            and pos.y() < by + bh + pad
        )
        if left_zone:
            if not self._fs_list.isVisible():
                self._place_fs_list()
        elif self._fs_list.isVisible():
            self._hide_fs_list()
        if bar_zone:
            if not self._fs_bar.isVisible():
                self._place_fs_bar()
        elif self._fs_bar.isVisible():
            self._hide_fs_bar()
        try:
            if now < self._fs_cursor_until:
                self.video_frame.unsetCursor()
            else:
                self.video_frame.setCursor(Qt.CursorShape.BlankCursor)
        except Exception:
            pass
