"""내 사진 뷰어 - 알씨 스타일 이미지 뷰어 + AI 도구 (PySide6)"""
import os
import re
import sys
import time
import traceback

import numpy as np
from PySide6.QtCore import (QFile, QFileInfo, QObject, QPoint, QPointF, QRect, QRectF, QRunnable, QSize, Qt,
                            QThreadPool, QTimer, Signal)
from PySide6.QtGui import (QAction, QActionGroup, QBrush, QColor, QFont, QFontDatabase, QIcon, QImage,
                           QImageReader, QKeySequence, QPainter, QPainterPath, QPen, QPixmap,
                           QTransform)
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QFrame, QGraphicsEllipseItem,
                               QGraphicsItem, QGraphicsPathItem, QGraphicsPixmapItem, QGraphicsRectItem,
                               QGraphicsScene, QGraphicsView, QHBoxLayout, QInputDialog, QLabel,
                               QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressDialog, QPushButton, QSlider, QToolBar,
                               QToolButton, QVBoxLayout, QWidget, QDockWidget)

import ctypes
from ctypes import wintypes

from PySide6.QtPrintSupport import QPrintDialog, QPrinter

import ai_tools
from browser import BrowserPage, fmt_size
from PySide6.QtCore import QAbstractNativeEventFilter, QSettings
from PySide6.QtWidgets import QCheckBox, QDialogButtonBox, QFormLayout, QSpinBox, QStackedWidget

APP_NAME = "내 사진 뷰어"
EXTS = {bytes(f).decode().lower() for f in QImageReader.supportedImageFormats()}


# ------------------------------------------------------------------ 변환 도우미
def qimage_to_bgra(img):
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = img.width(), img.height()
    arr = np.frombuffer(img.constBits(), np.uint8).reshape(h, img.bytesPerLine() // 4, 4)[:, :w]
    return arr.copy()


def bgra_to_qimage(arr):
    arr = np.ascontiguousarray(arr)
    h, w = arr.shape[:2]
    return QImage(arr.data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# ------------------------------------------------------------------ 아이콘
def _icon_font():
    fams = QFontDatabase.families()
    for name in ("Segoe Fluent Icons", "Segoe MDL2 Assets"):
        if name in fams:
            return name
    return None


ICON_FONT = None


def make_icon(draw, size=32):
    icon = QIcon()
    for mode, color in ((QIcon.Mode.Normal, QColor("#3a3a3a")), (QIcon.Mode.Disabled, QColor("#c4c4c4"))):
        pm = QPixmap(size * 2, size * 2)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        p.scale(2, 2)
        draw(p, size, color)
        p.end()
        pm.setDevicePixelRatio(2)
        icon.addPixmap(pm, mode)
    return icon


def glyph(code, fallback=""):
    def draw(p, s, color):
        p.setPen(color)
        if ICON_FONT:
            f = QFont(ICON_FONT)
            f.setPixelSize(int(s * 0.78))
            p.setFont(f)
            p.drawText(QRectF(0, 0, s, s), Qt.AlignmentFlag.AlignCenter, chr(code))
        else:
            f = QFont("Malgun Gothic")
            f.setPixelSize(int(s * 0.5))
            p.setFont(f)
            p.drawText(QRectF(0, 0, s, s), Qt.AlignmentFlag.AlignCenter, fallback)
    return make_icon(draw)


def draw_ai(p, s, color):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#a23be8"))
    p.drawRoundedRect(QRectF(3, 3, s - 6, s - 6), 7, 7)
    f = QFont("Segoe UI")
    f.setBold(True)
    f.setPixelSize(int(s * 0.5))
    p.setFont(f)
    p.setPen(QColor("white"))
    p.drawText(QRectF(3, 3, s - 6, s - 6), Qt.AlignmentFlag.AlignCenter, "Ai")


def draw_one(p, s, color):
    pen = QPen(color, 1.8)
    p.setPen(pen)
    p.drawRoundedRect(QRectF(5, 5, s - 10, s - 10), 2, 2)
    f = QFont("Segoe UI")
    f.setBold(True)
    f.setPixelSize(int(s * 0.3))
    p.setFont(f)
    p.drawText(QRectF(5, 5, s - 10, s - 10), Qt.AlignmentFlag.AlignCenter, "1:1")


def draw_fit(p, s, color):
    p.setPen(QPen(color, 1.8))
    a, b, L = 5, s - 5, 7
    for (x, y, dx, dy) in ((a, a, 1, 1), (b, a, -1, 1), (a, b, 1, -1), (b, b, -1, -1)):
        p.drawLine(QPointF(x, y), QPointF(x + dx * L, y))
        p.drawLine(QPointF(x, y), QPointF(x, y + dy * L))
    p.drawRect(QRectF(11, 11, s - 22, s - 22))


# ------------------------------------------------------------------ 백그라운드 작업
class _Signals(QObject):
    done = Signal(object)
    fail = Signal(str)
    prog = Signal(int)


class Task(QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.signals = _Signals()
        self.setAutoDelete(False)

    def run(self):
        try:
            self.signals.done.emit(self.fn(self.signals.prog.emit))
        except Exception as e:  # noqa
            traceback.print_exc()
            self.signals.fail.emit(str(e) or e.__class__.__name__)


# ------------------------------------------------------------------ 전역 단축키 (Ctrl+Shift+A)
HOTKEY_ID = 0x4D50


class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, cb):
        super().__init__()
        self.cb = cb

    def nativeEventFilter(self, event_type, message):
        if event_type in ("windows_generic_MSG", b"windows_generic_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam == HOTKEY_ID:  # WM_HOTKEY
                QTimer.singleShot(0, self.cb)
                return True, 0
        return False, 0


# ------------------------------------------------------------------ 뷰어
class Viewer(QGraphicsView):
    zoomChanged = Signal(float)
    hoverPixel = Signal(int, int)
    contextRequested = Signal(object)
    moved = Signal(object)
    selectionChanged = Signal()
    autoRequested = Signal(object)
    toolChanged = Signal()

    def __init__(self):
        super().__init__()
        self.sc = QGraphicsScene(self)
        self.setScene(self.sc)
        self.setBackgroundBrush(QColor(0, 0, 0))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setRenderHints(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.item = None
        self.checker = None
        self.fit_mode = "shrink"
        self.smooth = True
        self.zoom = 1.0
        self.img_size = QSize(0, 0)
        # 지우개
        self.erasing = False
        self.brush = 40
        self.strokes = []  # (QPainterPath, size)
        self._cur = None
        self._cur_item = None
        self._cursor_item = None
        # 영역 선택(Shift+드래그) / 붙여넣기 조각
        self.tool = "hand"  # hand(이동) / rect / lasso / auto
        self.sel_rect = None
        self.sel_mask = None  # 자유 모양·자동 선택이면 sel_rect 크기의 Grayscale8 마스크
        self._sel_item = None
        self._sel_start = None
        self._sel_kind = "rect"
        self._lasso = self._lasso_item = None
        self.float_item = None
        self._grip, self._resizing = None, False

    # --- 이미지
    def set_image(self, img, keep_view=False, checker=False):
        old = (self.zoom, self.fit_mode, self.horizontalScrollBar().value(),
               self.verticalScrollBar().value())
        self.end_erase()
        self._forget_overlays()
        self.sc.clear()
        self.img_size = img.size()
        self.checker = None
        if checker:
            tile = QPixmap(16, 16)
            tile.fill(QColor("#ffffff"))
            qp = QPainter(tile)
            qp.fillRect(0, 0, 8, 8, QColor("#cccccc"))
            qp.fillRect(8, 8, 8, 8, QColor("#cccccc"))
            qp.end()
            self.checker = QGraphicsRectItem(QRectF(0, 0, img.width(), img.height()))
            self.checker.setBrush(QBrush(tile))
            self.checker.setPen(QPen(Qt.PenStyle.NoPen))
            self.sc.addItem(self.checker)
        self.item = QGraphicsPixmapItem(QPixmap.fromImage(img))
        self.sc.addItem(self.item)
        self.sc.setSceneRect(QRectF(0, 0, img.width(), img.height()))
        if keep_view and old[1] is None:
            self.set_zoom(old[0])
            self.horizontalScrollBar().setValue(old[2])
            self.verticalScrollBar().setValue(old[3])
        elif keep_view:
            self.fit(old[1] == "fit")
        else:
            self.fit(False)

    def clear(self):
        self.end_erase()
        self._forget_overlays()
        self.sc.clear()
        self.item = None
        self.img_size = QSize(0, 0)

    def set_zoom(self, z, manual=False):
        z = max(0.02, min(32.0, z))
        self.resetTransform()
        self.scale(z, z)
        self.zoom = z
        if manual:
            self.fit_mode = None
        if self.item:
            self.apply_smooth()
        self.zoomChanged.emit(z)

    def apply_smooth(self):
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.smooth)
        if self.item:
            self.item.setTransformationMode(Qt.TransformationMode.SmoothTransformation if self.smooth
                                            else Qt.TransformationMode.FastTransformation)

    def contextMenuEvent(self, e):
        self.contextRequested.emit(e.globalPos())

    def fit(self, enlarge=False):
        if not self.item:
            return
        vw, vh = self.viewport().width(), self.viewport().height()
        z = min(vw / self.img_size.width(), vh / self.img_size.height())
        if not enlarge:
            z = min(z, 1.0)
        self.fit_mode = "fit" if enlarge else "shrink"
        self.set_zoom(z)

    def zoom_by(self, factor):
        if self.item:
            self.set_zoom(self.zoom * factor, manual=True)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.fit_mode and self.item:
            self.fit(self.fit_mode == "fit")

    def wheelEvent(self, e):
        it = self.float_item
        if it is not None:  # 붙여넣는 중에는 휠로 조각 크기를 바꾼다 (가운데 기준)
            pw, ph, old = it.pixmap().width(), it.pixmap().height(), it.scale()
            center = it.pos() + QPointF(pw * old / 2, ph * old / 2)
            new = max(0.05, min(20.0, old * 1.1 ** (e.angleDelta().y() / 120)))
            it.setScale(new)
            it.setPos(center - QPointF(pw * new / 2, ph * new / 2))
            return
        self.zoom_by(1.15 ** (e.angleDelta().y() / 120))

    def mouseDoubleClickEvent(self, e):
        if self.erasing:
            return
        if self.fit_mode:
            self.set_zoom(1.0, manual=True)
        else:
            self.fit(False)

    # --- 영역 선택 / 붙여넣기 조각
    def _forget_overlays(self):  # sc.clear() 가 항목을 지우기 전에 참조만 버린다
        self.sel_rect = self.sel_mask = self._sel_item = self._sel_start = self.float_item = None
        self._lasso = self._lasso_item = None
        self._grip, self._resizing = None, False

    def clear_sel(self):
        for name in ("_sel_item", "_lasso_item"):
            it = getattr(self, name)
            if it is not None:
                self.sc.removeItem(it)
                setattr(self, name, None)
        self._lasso = None
        self.sel_rect = self.sel_mask = None
        self.selectionChanged.emit()

    def _restore_drag(self):
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag if self.tool == "hand"
                         else QGraphicsView.DragMode.NoDrag)
        if self.tool == "hand":
            self.viewport().unsetCursor()
        else:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def set_tool(self, tool):
        self.tool = tool
        if self.float_item is None and not self.erasing:
            self._restore_drag()
        self.toolChanged.emit()

    def set_mask_selection(self, rect, mask):
        """자유 모양/자동 선택 결과를 표시한다. mask: rect 크기의 Grayscale8 QImage."""
        self.clear_sel()
        self.sel_rect, self.sel_mask = rect, mask
        blue = QImage(rect.size(), QImage.Format.Format_ARGB32)
        blue.fill(QColor(74, 163, 255))
        blue.setAlphaChannel(mask)
        it = QGraphicsPixmapItem(QPixmap.fromImage(blue))
        it.setPos(rect.x(), rect.y())
        it.setOpacity(0.45)
        it.setZValue(6)
        self.sc.addItem(it)
        self._sel_item = it
        self.selectionChanged.emit()

    def _finish_lasso(self):
        path, self._lasso = self._lasso, None
        if self._lasso_item is not None:
            self.sc.removeItem(self._lasso_item)
            self._lasso_item = None
        r = path.boundingRect().toAlignedRect().intersected(QRect(0, 0, self.img_size.width(), self.img_size.height()))
        if r.width() < 4 or r.height() < 4:
            self.clear_sel()
            return
        m = QImage(r.size(), QImage.Format.Format_Grayscale8)
        m.fill(0)
        qp = QPainter(m)
        qp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        qp.translate(-r.x(), -r.y())
        qp.fillPath(path, QColor(255, 255, 255))
        qp.end()
        self.set_mask_selection(r, m)
        self.set_tool("hand")

    def begin_float(self, img):
        """붙여넣을 조각을 띄운다. 사진보다 크면 처음에 사진의 80% 안으로 줄인다."""
        self.drop_float()
        self.clear_sel()
        pw, ph = img.width(), img.height()
        it = QGraphicsPixmapItem(QPixmap.fromImage(img))
        it.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        it.setZValue(7)
        s0 = min(1.0, 0.8 * max(1, self.img_size.width()) / pw, 0.8 * max(1, self.img_size.height()) / ph)
        it.setScale(s0)
        c = self.mapToScene(self.viewport().rect().center())
        it.setPos(c.x() - pw * s0 / 2, c.y() - ph * s0 / 2)
        frame = QGraphicsRectItem(0, 0, pw, ph, it)  # 점선 테두리 (조각과 같이 커지고 작아진다)
        frame.setPen(QPen(QColor("#4aa3ff"), 0, Qt.PenStyle.DashLine))
        grip = QGraphicsRectItem(-12, -12, 12, 12, it)  # 오른쪽 아래 크기 조절 손잡이 (화면에서 항상 같은 크기)
        grip.setPos(pw, ph)
        grip.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, True)
        grip.setBrush(QBrush(QColor("#4aa3ff")))
        grip.setPen(QPen(QColor("white"), 1))
        grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._grip = grip
        self._resizing = False
        self.sc.addItem(it)
        self.float_item = it
        self.setDragMode(QGraphicsView.DragMode.NoDrag)  # 끌면 조각이 움직이도록

    def float_resize(self, s):
        it = self.float_item
        s = max(0.05, min(20.0, s))
        it.setScale(s)

    def drop_float(self):
        if self.float_item is not None:
            self.sc.removeItem(self.float_item)
            self.float_item = None
            self._restore_drag()

    # --- 지우개
    def begin_erase(self, size):
        self.erasing = True
        self.brush = size
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self._cursor_item = QGraphicsEllipseItem(0, 0, size, size)
        self._cursor_item.setPen(QPen(QColor("white"), 0))
        self._cursor_item.setZValue(10)
        self._cursor_item.hide()
        self.sc.addItem(self._cursor_item)

    def end_erase(self):
        self.erasing = False
        self.strokes = []
        self._cur = self._cur_item = None
        if self._cursor_item is not None:
            try:
                self.sc.removeItem(self._cursor_item)
            except RuntimeError:
                pass
            self._cursor_item = None
        if hasattr(self, "_stroke_items"):
            for it in self._stroke_items:
                try:
                    self.sc.removeItem(it)
                except RuntimeError:
                    pass
        self._stroke_items = []
        self._restore_drag()

    def set_brush(self, size):
        self.brush = size
        if self._cursor_item:
            c = self._cursor_item.rect().center()
            self._cursor_item.setRect(c.x() - size / 2, c.y() - size / 2, size, size)

    def mask_array(self):
        m = QImage(self.img_size, QImage.Format.Format_Grayscale8)
        m.fill(0)
        p = QPainter(m)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        for path, size in self.strokes:
            p.setPen(QPen(QColor(255, 255, 255), size, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(path)
        p.end()
        w, h = m.width(), m.height()
        return np.frombuffer(m.constBits(), np.uint8).reshape(h, m.bytesPerLine())[:, :w].copy()

    def mousePressEvent(self, e):
        if self.erasing and e.button() == Qt.MouseButton.LeftButton:
            p = self.mapToScene(e.position().toPoint())
            self._cur = QPainterPath(p)
            self._cur.lineTo(p + QPointF(0.01, 0))
            pen = QPen(QColor(255, 50, 50, 140), self.brush, Qt.PenStyle.SolidLine,
                       Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            self._cur_item = self.sc.addPath(self._cur, pen)
            self._cur_item.setZValue(5)
            self._stroke_items.append(self._cur_item)
            return
        if (e.button() == Qt.MouseButton.LeftButton and self.float_item is not None
                and self.itemAt(e.position().toPoint()) is self._grip):
            self._resizing = True
            return
        shift = bool(e.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if (e.button() == Qt.MouseButton.LeftButton and self.item and self.float_item is None
                and not self.erasing and (shift or self.tool != "hand")):
            self.clear_sel()
            self._sel_start = self.mapToScene(e.position().toPoint())
            self._sel_kind = "lasso" if (self.tool == "lasso" and not shift) else "rect"
            if self._sel_kind == "lasso":
                self._lasso = QPainterPath(self._sel_start)
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        self.moved.emit(e.position().toPoint())
        p = self.mapToScene(e.position().toPoint())
        x, y = int(p.x()), int(p.y())
        if self.item and 0 <= x < self.img_size.width() and 0 <= y < self.img_size.height():
            self.hoverPixel.emit(x, y)
        if self.erasing:
            if self._cursor_item:
                s = self.brush
                self._cursor_item.setRect(p.x() - s / 2, p.y() - s / 2, s, s)
                self._cursor_item.show()
            if self._cur is not None:
                self._cur.lineTo(p)
                self._cur_item.setPath(self._cur)
            return
        if self._resizing and self.float_item is not None:
            it = self.float_item
            self.float_resize((p.x() - it.x()) / it.pixmap().width())
            return
        if self._sel_start is not None and self._sel_kind == "lasso":
            self._lasso.lineTo(p)
            if self._lasso_item is None:
                self._lasso_item = self.sc.addPath(self._lasso, QPen(QColor("white"), 0, Qt.PenStyle.DashLine))
                self._lasso_item.setZValue(6)
            else:
                self._lasso_item.setPath(self._lasso)
            return
        if self._sel_start is not None:
            r = QRectF(self._sel_start, p).normalized().intersected(self.sc.sceneRect())
            if self._sel_item is None:
                self._sel_item = self.sc.addRect(r, QPen(QColor("white"), 0, Qt.PenStyle.DashLine),
                                                 QBrush(QColor(74, 163, 255, 60)))
                self._sel_item.setZValue(6)
            self._sel_item.setRect(r)
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self.erasing and self._cur is not None:
            self.strokes.append((self._cur, self.brush))
            self._cur = self._cur_item = None
            return
        if self._resizing:
            self._resizing = False
            return
        if self._sel_start is not None:
            self._sel_start = None
            self._restore_drag()
            if self._sel_kind == "lasso":
                self._finish_lasso()
                return
            r = self._sel_item.rect().toAlignedRect() if self._sel_item is not None else None
            if r is None or r.width() < 3 or r.height() < 3:
                self.clear_sel()
                return
            self.sel_rect = r
            if self.tool == "auto":
                self.autoRequested.emit(r)  # 물체 윤곽 찾기는 MainWindow 가 처리
            elif self.tool == "rect":
                self.set_tool("hand")
            self.selectionChanged.emit()
            return
        super().mouseReleaseEvent(e)


# ------------------------------------------------------------------ 영역 캡처
class CaptureOverlay(QWidget):
    captured = Signal(QImage)
    cancelled = Signal()

    def __init__(self, pm):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)
        self.pm = pm
        self.a = self.b = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.showFullScreen()

    def sel(self):
        if self.a is None:
            return None
        return QRectF(self.a, self.b).normalized().toRect()

    def paintEvent(self, e):
        p = QPainter(self)
        p.drawPixmap(self.rect(), self.pm)
        p.fillRect(self.rect(), QColor(0, 0, 0, 110))
        r = self.sel()
        if r and r.width() > 1:
            sx = self.pm.width() / self.width()
            p.drawPixmap(r, self.pm, QRectF(r.x() * sx, r.y() * sx, r.width() * sx, r.height() * sx))
            p.setPen(QPen(QColor("#4aa3ff"), 2))
            p.drawRect(r)
            p.setPen(QColor("white"))
            p.drawText(r.x() + 4, max(14, r.y() - 6), f"{int(r.width() * sx)} x {int(r.height() * sx)}")

    def mousePressEvent(self, e):
        self.a = self.b = e.position()
        self.update()

    def mouseMoveEvent(self, e):
        if self.a is not None:
            self.b = e.position()
            self.update()

    def mouseReleaseEvent(self, e):
        r = self.sel()
        self.close()
        if r and r.width() > 4 and r.height() > 4:
            sx = self.pm.width() / self.width()
            self.captured.emit(self.pm.copy(int(r.x() * sx), int(r.y() * sx), int(r.width() * sx),
                                            int(r.height() * sx)).toImage())
        else:
            self.cancelled.emit()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.close()
            self.cancelled.emit()


# ------------------------------------------------------------------ 컨테이너(화살표 오버레이)
class Stage(QWidget):
    def __init__(self, viewer):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(viewer)
        self.overlays = []

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.relayout()

    def relayout(self):
        for w, place in self.overlays:
            place(w, self.width(), self.height())


NAV_STYLE = """
QToolButton{background:rgba(0,0,0,70);color:rgba(255,255,255,170);border:none;border-radius:26px;}
QToolButton:hover{background:rgba(0,0,0,170);color:white;}
"""


# ------------------------------------------------------------------ 메인 윈도우
class MainWindow(QMainWindow):
    def __init__(self, start_path=None):
        super().__init__()
        self.resize(1280, 800)
        self.setAcceptDrops(True)
        self.files, self.index = [], -1
        self.path = None
        self.image = None
        self.has_alpha = False
        self.modified = False
        self.history = []
        self.orig_image = None
        self.tasks = []
        self.progress = None

        self.viewer = Viewer()
        self.viewer.zoomChanged.connect(lambda z: self.lbl_zoom.setText(f"{round(z * 100)}%"))
        self.viewer.hoverPixel.connect(self.on_hover)
        self.viewer.contextRequested.connect(self.show_context_menu)
        self.viewer.moved.connect(self.nav_hover)
        self.viewer.selectionChanged.connect(self.update_ui)
        self.viewer.toolChanged.connect(self.update_ui)
        self.viewer.autoRequested.connect(self.run_auto_cutout)
        self.stage = Stage(self.viewer)
        self.browser = BrowserPage(EXTS, natural_key)
        self.browser.openImage.connect(self.open_from_browser)
        self.browser.selectionChanged.connect(self.update_ui)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.stage)
        self.stack.addWidget(self.browser)
        self.setCentralWidget(self.stack)
        self.mode = "view"
        self.cfg = QSettings("MyPhotoViewer", "Viewer")
        self.viewer.smooth = self.cfg.value("smooth", True, type=bool)
        self._hk_filter = None
        self.set_global_hotkey(self.cfg.value("global_cap", False, type=bool))

        self.build_actions()
        self.build_toolbar()
        self.build_status()
        self.build_overlays()

        self.slide = QTimer(self)
        self.slide.setInterval(int(self.cfg.value("slide_sec", 3)) * 1000)
        self.slide.timeout.connect(lambda: self.navigate(1, silent=True))

        self.update_ui()
        if start_path:
            QTimer.singleShot(0, lambda: self.open_path(start_path))

    # ---------------------------------------------------------- UI 구성
    def act(self, text, slot, shortcut=None, icon=None):
        a = QAction(text, self)
        if icon:
            a.setIcon(icon)
        if shortcut:
            keys = shortcut if isinstance(shortcut, (list, tuple)) else [shortcut]
            a.setShortcuts([QKeySequence(k) for k in keys])
        a.triggered.connect(lambda checked=False: slot())
        self.addAction(a)
        return a

    def build_actions(self):
        global ICON_FONT
        ICON_FONT = _icon_font()
        g = glyph
        self.a_list = self.act("목록보기", self.show_list, "Ctrl+L", g(0xE8FD, "☰"))
        self.a_big = self.act("크게보기", self.show_view, None, make_icon(draw_fit))
        self.a_full = self.act("전체화면", self.toggle_full, ["X", "F11", "Alt+Return"], g(0xE740, "⛶"))
        self.a_slide = self.act("연속보기", self.toggle_slide, ["S", "F5"], g(0xE768, "▶"))
        self.a_slide.setCheckable(True)
        self.a_left = self.act("-90° 회전", lambda: self.rotate(-90), "Ctrl+Left", g(0xE7A7, "↺"))
        self.a_right = self.act("90° 회전", lambda: self.rotate(90), ["Ctrl+Right", "R"], g(0xE7A6, "↻"))
        self.a_zout = self.act("축소", lambda: self.viewer.zoom_by(1 / 1.25), ["-", "Ctrl+-"], g(0xE71F, "−"))
        self.a_zin = self.act("확대", lambda: self.viewer.zoom_by(1.25), ["=", "+", "Ctrl+="], g(0xE8A3, "+"))
        self.a_orig = self.act("원본크기", lambda: self.viewer.set_zoom(1.0, True), "1", make_icon(draw_one))
        self.a_fit = self.act("창 맞춤", lambda: self.viewer.fit(True), ["0", "Ctrl+0"], make_icon(draw_fit))
        self.a_copy = self.act("복사", self.copy_image, "Ctrl+C", g(0xE8C8, "⧉"))
        self.a_paste = self.act("붙여넣기", self.paste, "Ctrl+V", g(0xE77F, "P"))
        self.a_cut = self.act("잘라내기", self.cut, "Ctrl+X", g(0xE8C6, "✂"))
        self.a_del = self.act("삭제", self.delete_file, "Delete", g(0xE74D, "🗑"))
        self.a_ren = self.act("이름변경", self.rename_file, "F2", g(0xE8AC, "A"))
        self.a_cap = self.act("캡처하기", self.capture, "Ctrl+Shift+A", g(0xE7A8, "✂"))
        self.a_prev = self.act("이전", lambda: self.navigate(-1), ["Left", "PgUp", "Backspace"])
        self.a_next = self.act("다음", lambda: self.navigate(1), ["Right", "PgDown", "Space"])
        self.a_home = self.act("처음", lambda: self.goto(0), "Home")
        self.a_end = self.act("끝", lambda: self.goto(len(self.files) - 1), "End")
        self.a_open = self.act("파일 열기...", self.open_dialog, "Ctrl+O")
        self.a_save = self.act("다른 이름으로 저장", self.save_as, ["Ctrl+S", "Ctrl+Shift+S"])
        self.a_undo = self.act("실행 취소", self.undo, "Ctrl+Z")
        self.a_revert = self.act("원본으로 되돌리기", self.revert)
        self.a_smooth = self.act("이미지를 부드럽게", self.toggle_smooth, "M")
        self.a_smooth.setCheckable(True)
        self.a_smooth.setChecked(self.viewer.smooth)
        self.a_arrange = self.act("이미지 배치", self.cycle_arrange, "D")
        self.a_print = self.act("인쇄하기", self.print_image, "Ctrl+P")
        self.a_props = self.act("파일 속성", self.file_properties)
        self.a_rotdlg = self.act("회전하기", self.rotate_dialog, "Ctrl+T")
        self.a_resize = self.act("크기변경", self.resize_dialog, "Ctrl+R")
        self.a_convert = self.act("포맷변환", self.convert_dialog, "Ctrl+E")
        self.a_batch = self.act("일괄편집", self.batch_edit, "F3")
        self.a_pixel = self.act("픽셀정보", self.toggle_pixel, "Alt+P")
        self.a_pixel.setCheckable(True)
        self.a_pixel.setChecked(True)
        self.a_camera = self.act("카메라 정보", self.camera_info, "F12")
        self.a_lasso = self.act("자유 모양 선택", lambda: self.mode == "view" and self.set_tool("lasso"), "L")
        self.a_auto = self.act("자동 따오기", lambda: self.mode == "view" and self.set_tool("auto"), "A")
        self.a_help = self.act("도움말", self.show_help, "F1")
        self.a_prefs = self.act("환경설정", self.prefs_dialog, "F4")
        self.a_esc = self.act("취소", self.on_escape, "Esc")
        self.a_enter = self.act("적용", self.on_enter, ["Return", "Enter"])
        self.addAction(self.a_list)

    def make_toolbar(self, name):
        tb = QToolBar(name)
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(22, 22))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        tb.setStyleSheet("""
            QToolBar{background:white;border:none;border-bottom:1px solid #d9d9d9;spacing:0px;padding:2px 6px;}
            QToolButton{border:1px solid transparent;border-radius:3px;padding:3px 3px 1px 3px;
                        min-width:42px;font-family:'Malgun Gothic';font-size:8pt;color:#222;}
            QToolButton:hover{background:#eef3fb;border-color:#d6e2f5;}
            QToolButton:checked{background:#dfe9fa;border-color:#b9cdee;}
            QToolButton:disabled{color:#bbb;}
            QToolButton::menu-indicator{subcontrol-position:bottom center;subcontrol-origin:padding;bottom:-1px;}
            QToolBar::separator{background:#e3e3e3;width:1px;margin:5px 5px;}
        """)
        self.addToolBar(tb)
        return tb

    def build_toolbar(self):
        self.ai_buttons = []

        def ai():
            b = self.menu_button("AI 도구", make_icon(draw_ai), self.ai_menu())
            self.ai_buttons.append(b)
            return b

        def edit():
            return self.menu_button("편집하기", glyph(0xE70F, "✎"), self.edit_menu())

        def more():
            return self.menu_button("더보기", glyph(0xE712, "…"), self.more_menu())

        # 크게보기(사진 보기) 화면
        tb = self.tb_view = self.make_toolbar("view")
        for a in (self.a_list, self.a_full, self.a_slide):
            tb.addAction(a)
        tb.addSeparator()
        tb.addWidget(ai())
        tb.addSeparator()
        for a in (self.a_left, self.a_right):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_zout, self.a_zin, self.a_orig, self.a_fit):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_copy, self.a_del, self.a_ren):
            tb.addAction(a)
        tb.addSeparator()
        tb.addWidget(self.menu_button("선택", glyph(0xE8B3, "▭"), self.select_menu()))
        tb.addWidget(edit())
        tb.addAction(self.a_cap)
        tb.addSeparator()
        tb.addWidget(more())

        # 목록보기 화면
        tl = self.tb_list = self.make_toolbar("list")
        for a in (self.a_big, self.a_slide):
            tl.addAction(a)
        tl.addSeparator()
        tl.addWidget(self.menu_button("보기형식", glyph(0xE80A, "▦"), self.view_menu()))
        tl.addWidget(self.menu_button("정렬", glyph(0xE8CB, "↕"), self.sort_menu()))
        tl.addSeparator()
        tl.addWidget(ai())
        tl.addSeparator()
        for a in (self.a_left, self.a_right):
            tl.addAction(a)
        tl.addSeparator()
        for a in (self.a_copy, self.a_paste, self.a_cut, self.a_del, self.a_ren):
            tl.addAction(a)
        tl.addSeparator()
        tl.addWidget(edit())
        tl.addAction(self.a_cap)
        tl.addSeparator()
        tl.addWidget(more())
        tl.hide()
        self.toolbar = tb

    def select_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)

        def add(text, fn):
            m.addAction(text).triggered.connect(lambda checked=False: fn())

        add("사각형 선택\tShift+드래그", lambda: self.set_tool("rect"))
        add("자유 모양 선택 (그려서 오리기)\tL", lambda: self.set_tool("lasso"))
        add("자동 따오기 (물체를 네모로 감싸기)\tA", lambda: self.set_tool("auto"))
        m.addSeparator()
        add("선택 영역 복사\tCtrl+C", self.copy_image)
        add("붙여넣기\tCtrl+V", self.paste)
        m.addSeparator()
        add("선택 해제 / 이동으로 돌아가기\tEsc", self.cancel_select)
        return m

    def set_tool(self, tool):
        if self.viewer.float_item is not None or self.viewer.erasing or not self.ensure_view():
            return
        self.viewer.clear_sel()
        self.viewer.set_tool(tool)

    def cancel_select(self):
        self.viewer.clear_sel()
        self.viewer.set_tool("hand")

    def run_auto_cutout(self, rect):
        if self.image is None:
            return
        r = rect.intersected(QRect(0, 0, self.image.width(), self.image.height()))
        arr = qimage_to_bgra(self.image)

        def done(mask):
            h, w = mask.shape
            q = QImage(mask.data, w, h, w, QImage.Format.Format_Grayscale8).copy()
            self.viewer.set_mask_selection(r, q)
            self.viewer.set_tool("hand")
            self.statusBar().showMessage("물체를 찾았어요. Ctrl+C 로 복사하세요. (Esc: 해제)", 5000)

        self.run_task("물체 윤곽을 찾는 중입니다...", lambda p: ai_tools.auto_cutout(
            arr, (r.x(), r.y(), r.width(), r.height()), p), done)

    def view_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)
        grp = QActionGroup(m)
        for text, key in (("미리보기", "preview"), ("큰 아이콘", "large"), ("아이콘", "icon"),
                          ("간단히", "simple"), ("자세히", "detail"), ("필름형식", "film")):
            a = m.addAction(text)
            a.setCheckable(True)
            a.setChecked(key == "preview")
            a.setActionGroup(grp)
            a.triggered.connect(lambda checked=False, k=key: self.browser.set_view(k))
        m.addSeparator()
        a = m.addAction("미리보기 창")
        a.setCheckable(True)
        a.setChecked(True)
        a.triggered.connect(lambda checked: self.browser.preview.setVisible(checked))
        a = m.addAction("카메라 정보 창")
        a.triggered.connect(self.camera_info)
        return m

    def sort_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)
        g1, g2 = QActionGroup(m), QActionGroup(m)
        for key in ("이름", "종류", "크기", "날짜"):
            a = m.addAction(key)
            a.setCheckable(True)
            a.setChecked(key == "이름")
            a.setActionGroup(g1)
            a.triggered.connect(lambda checked=False, k=key: self.browser.set_sort(key=k))
        m.addSeparator()
        for text, desc in (("오름차순", False), ("내림차순", True)):
            a = m.addAction(text)
            a.setCheckable(True)
            a.setChecked(not desc)
            a.setActionGroup(g2)
            a.triggered.connect(lambda checked=False, d=desc: self.browser.set_sort(desc=d))
        return m

    def menu_button(self, text, icon, menu):
        b = QToolButton()
        b.setText(text)
        b.setIcon(icon)
        b.setIconSize(QSize(22, 22))
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        b.setMenu(menu)
        return b

    MENU_STYLE = ("QMenu{background:white;border:1px solid #9aa;font-family:'Malgun Gothic';font-size:9pt;padding:2px;}"
                  "QMenu::item{padding:4px 22px;}QMenu::item:selected{background:#cfe3fb;color:black;}"
                  "QMenu::item:disabled{color:#aaa;}")

    def ai_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)
        self.ai_actions = []
        for text, fn in (("AI 화질 개선", self.ai_enhance), ("AI 배경 제거", self.ai_bg),
                         ("AI 텍스트 추출", self.ai_ocr), ("AI 얼굴 모자이크", self.ai_face),
                         ("AI 지우개", self.ai_erase)):
            a = m.addAction(text)
            a.triggered.connect(lambda checked=False, f=fn: f())
            self.ai_actions.append(a)
        return m

    def edit_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)
        for a, key in ((self.a_rotdlg, "Ctrl+T"), (self.a_resize, "Ctrl+R"), (self.a_convert, "Ctrl+E")):
            m.addAction(f"{a.text()}\t{key}").triggered.connect(lambda checked=False, f=a.trigger: f())
        m.addSeparator()
        m.addAction("일괄편집\tF3").triggered.connect(lambda checked=False: self.batch_edit())
        return m

    def more_menu(self):
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)

        def add(text, fn):
            m.addAction(text).triggered.connect(lambda checked=False: fn())

        add("다른 이름으로 저장\tCtrl+S", self.save_as)
        add("인쇄하기\tCtrl+P", self.print_image)
        add("파일 속성", self.file_properties)
        m.addSeparator()
        add("도움말\tF1", self.show_help)
        m.addSeparator()
        add("제품정보", self.show_about)
        add("환경설정\tF4", self.prefs_dialog)
        return m

    def build_status(self):
        sb = self.statusBar()
        sb.setStyleSheet("QStatusBar{background:#f3f3f3;border-top:1px solid #d0d0d0;}"
                         "QLabel{font-family:'Malgun Gothic';font-size:8pt;color:#222;padding:0 10px;}")
        sb.setSizeGripEnabled(False)
        self.lbl_idx, self.lbl_dim, self.lbl_size, self.lbl_zoom = (QLabel("0 / 0"), QLabel(""), QLabel(""), QLabel(""))
        self.lbl_pos, self.lbl_rgb = QLabel(""), QLabel("")
        self.lbl_d = QLabel("D")
        self.lbl_d.setStyleSheet("QLabel{background:#d9d9d9;color:#fff;padding:0 5px;margin:2px 0;}")
        for w in (self.lbl_idx, self.lbl_dim, self.lbl_size, self.lbl_zoom):
            sb.addWidget(w)
        self.lbl_hint = QLabel("")
        self.lbl_hint.setStyleSheet("QLabel{color:#2d6cdf;}")
        sb.addWidget(self.lbl_hint, 1)
        for w in (self.lbl_pos, self.lbl_d, self.lbl_rgb):
            sb.addPermanentWidget(w)

    def build_overlays(self):
        def nav(code, fb):
            b = QToolButton(self.stage)
            b.setFixedSize(52, 52)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(NAV_STYLE)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            f = QFont(ICON_FONT or "Malgun Gothic")
            f.setPixelSize(22)
            b.setFont(f)
            b.setText(chr(code) if ICON_FONT else fb)
            return b

        self.btn_prev = nav(0xE76B, "‹")
        self.btn_next = nav(0xE76C, "›")
        self.btn_prev.clicked.connect(lambda: self.navigate(-1))
        self.btn_next.clicked.connect(lambda: self.navigate(1))
        self.stage.overlays.append((self.btn_prev, lambda w, W, H: w.move(14, (H - 52) // 2)))
        self.stage.overlays.append((self.btn_next, lambda w, W, H: w.move(W - 66, (H - 52) // 2)))

        # 지우개 패널
        p = QFrame(self.stage)
        p.setStyleSheet("QFrame{background:rgba(25,25,25,225);border-radius:8px;}"
                        "QLabel{color:white;font-family:'Malgun Gothic';font-size:9pt;background:transparent;}"
                        "QPushButton{font-family:'Malgun Gothic';padding:5px 14px;border-radius:4px;border:none;}")
        lay = QHBoxLayout(p)
        lay.setContentsMargins(14, 8, 14, 8)
        lay.addWidget(QLabel("AI 지우개 - 지울 부분을 칠하세요   브러시 크기"))
        self.sld = QSlider(Qt.Orientation.Horizontal)
        self.sld.setRange(5, 300)
        self.sld.setFixedWidth(140)
        self.sld.valueChanged.connect(self.viewer.set_brush)
        lay.addWidget(self.sld)
        ok = QPushButton("지우기 (Enter)")
        ok.setStyleSheet("background:#3b82f6;color:white;")
        ok.clicked.connect(self.apply_erase)
        no = QPushButton("취소 (Esc)")
        no.setStyleSheet("background:#555;color:white;")
        no.clicked.connect(self.cancel_erase)
        lay.addWidget(ok)
        lay.addWidget(no)
        p.adjustSize()
        p.hide()
        self.erase_panel = p
        self.stage.overlays.append((p, lambda w, W, H: w.move((W - w.width()) // 2, 14)))

    # ---------------------------------------------------------- 파일 / 탐색
    def open_dialog(self):
        flt = "이미지 (" + " ".join(f"*.{e}" for e in sorted(EXTS)) + ");;모든 파일 (*.*)"
        start = os.path.dirname(self.path) if self.path else ""
        p, _ = QFileDialog.getOpenFileName(self, "파일 열기", start, flt)
        if p:
            self.open_path(p)

    def read_image(self, path):
        r = QImageReader(path)
        r.setAutoTransform(True)
        img = r.read()
        if img.isNull():
            return None, False
        alpha = img.hasAlphaChannel()
        img = img.convertToFormat(QImage.Format.Format_ARGB32 if alpha else QImage.Format.Format_RGB32)
        return img, alpha

    def open_path(self, path):
        path = os.path.abspath(path)
        if os.path.isdir(path):
            folder, target = path, None
        else:
            folder, target = os.path.dirname(path), path
        if not self.confirm_discard():
            return
        files = sorted((os.path.join(folder, f) for f in os.listdir(folder)
                        if f.rsplit(".", 1)[-1].lower() in EXTS and "." in f),
                       key=lambda p: natural_key(os.path.basename(p)))
        if not files:
            QMessageBox.information(self, APP_NAME, "폴더에 열 수 있는 이미지가 없습니다.")
            return
        self.files = files
        idx = 0
        if target:
            try:
                idx = [os.path.normcase(f) for f in files].index(os.path.normcase(target))
            except ValueError:
                idx = 0
        self.show_index(idx)

    def show_index(self, i):
        img, alpha = self.read_image(self.files[i])
        if img is None:
            QMessageBox.warning(self, APP_NAME, f"이미지를 열 수 없습니다:\n{self.files[i]}")
            return False
        self.index = i
        self.path = self.files[i]
        self.set_loaded(img, alpha)
        self.set_mode("view")
        return True

    def set_loaded(self, img, alpha):
        self.image, self.has_alpha = img, alpha
        self.orig_image = img
        self.history = []
        self.modified = False
        self.viewer.set_image(img, checker=alpha)
        self.update_ui()

    def confirm_discard(self):
        if not self.modified:
            return True
        r = QMessageBox.question(self, APP_NAME, "편집한 내용이 저장되지 않았습니다. 저장할까요?",
                                 QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                                 | QMessageBox.StandardButton.Cancel)
        if r == QMessageBox.StandardButton.Save:
            return self.save_as()
        return r == QMessageBox.StandardButton.Discard

    def navigate(self, d, silent=False):
        if len(self.files) < 2 or self.viewer.erasing or self.mode != "view":
            return
        if not self.confirm_discard():
            self.a_slide.setChecked(False)
            self.slide.stop()
            return
        self.modified = False
        self.show_index((self.index + d) % len(self.files))

    def goto(self, i):
        if 0 <= i < len(self.files) and i != self.index and not self.viewer.erasing:
            if self.confirm_discard():
                self.modified = False
                self.show_index(i)

    def toggle_full(self):
        if self.isFullScreen():
            self.showNormal()
            self.toolbar.show()
            self.statusBar().show()
        else:
            self.showFullScreen()
            self.toolbar.hide()
            self.statusBar().hide()

    def set_mode(self, mode):
        self.mode = mode
        self.stack.setCurrentIndex(0 if mode == "view" else 1)
        self.toolbar = self.tb_view if mode == "view" else self.tb_list
        self.tb_view.setVisible(mode == "view" and not self.isFullScreen())
        self.tb_list.setVisible(mode == "list" and not self.isFullScreen())
        self.update_ui()

    def show_list(self):
        if self.viewer.erasing or not self.confirm_discard():
            return
        self.modified = False
        folder = os.path.dirname(self.path) if self.path else (
            self.browser.folder or os.path.expanduser("~/Pictures"))
        self.browser.set_folder(folder, select=self.path)
        self.set_mode("list")

    def show_view(self):
        img = self.browser.first_selected_image()
        if img:
            self.open_from_browser(img)
        elif self.image is not None:
            self.set_mode("view")

    def open_from_browser(self, path):
        if not self.confirm_discard():
            return False
        self.modified = False
        self.files = self.browser.image_files()
        try:
            i = self.files.index(path)
        except ValueError:
            return False
        return self.show_index(i)

    def ensure_view(self):
        """목록보기에서 사진 편집 기능을 누르면 선택한 사진을 크게 열어서 적용한다."""
        if self.mode == "view":
            return self.image is not None
        img = self.browser.first_selected_image()
        return bool(img) and self.open_from_browser(img)

    def nav_hover(self, pt):
        show = len(self.files) > 1 and self.mode == "view" and not self.viewer.erasing
        self.btn_prev.setVisible(show and pt.x() < 90)
        self.btn_next.setVisible(show and pt.x() > self.stage.width() - 90)

    def toggle_pixel(self):
        on = self.a_pixel.isChecked()
        for w in (self.lbl_pos, self.lbl_d, self.lbl_rgb):
            w.setVisible(on and self.mode == "view")

    def toggle_slide(self):
        if self.a_slide.isChecked() and len(self.files) > 1:
            self.slide.start()
        else:
            self.a_slide.setChecked(False)
            self.slide.stop()

    def on_escape(self):
        if self.viewer.erasing:
            self.cancel_erase()
        elif self.viewer.float_item is not None:
            self.viewer.drop_float()
            self.update_ui()
        elif self.viewer.sel_rect is not None or self.viewer.tool != "hand":
            self.cancel_select()
        elif self.isFullScreen():
            self.toggle_full()

    def on_enter(self):
        if self.viewer.float_item is not None:
            self.commit_float()
        else:
            self.apply_erase()

    # ---------------------------------------------------------- 영역 복사 / 붙여넣기
    def cut(self):
        if self.mode == "list":
            self.browser.copy(cut=True)

    def paste(self):
        if self.mode == "list":
            return self.browser.paste()
        if self.image is None or self.viewer.erasing:
            return
        img = QApplication.clipboard().image()
        if img.isNull():
            self.statusBar().showMessage("붙여넣을 사진이 클립보드에 없습니다.", 3000)
            return
        self.viewer.begin_float(img)
        self.update_ui()
        self.statusBar().showMessage("끌어서 옮기고, 휠이나 파란 점으로 크기를 맞춘 뒤 Enter 로 붙이세요. (Esc: 취소)", 8000)

    def commit_float(self):
        it = self.viewer.float_item
        if it is None or self.image is None:
            return
        piece = it.pixmap().toImage()
        sc = it.scale()
        if abs(sc - 1) > 0.001:
            piece = piece.scaled(max(1, round(piece.width() * sc)), max(1, round(piece.height() * sc)),
                                 Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        pos = QPoint(round(it.pos().x()), round(it.pos().y()))
        self.viewer.drop_float()
        base = self.image.convertToFormat(QImage.Format.Format_ARGB32)
        qp = QPainter(base)
        qp.drawImage(pos, piece)
        qp.end()
        self.apply_edit(base)

    # ---------------------------------------------------------- 상태 표시
    def update_ui(self):
        self._update_ui()
        self.refresh_hint()

    def refresh_hint(self):
        v = self.viewer
        if self.mode == "list":
            t = "Ctrl+A 전체 선택  ·  Ctrl+C 복사  ·  Ctrl+X 잘라내기  ·  Ctrl+V 붙여넣기  ·  더블클릭: 크게 보기"
        elif self.image is None:
            t = "사진을 끌어다 놓거나 Ctrl+O 로 열어 보세요."
        elif v.erasing:
            t = "지울 곳을 브러시로 칠한 뒤 Enter 로 지우기  ·  Esc 취소"
        elif v.float_item is not None:
            t = "끌어서 이동  ·  마우스 휠 또는 오른쪽 아래 파란 점 끌기: 크기 조절  ·  Enter 로 붙이기  ·  Esc 취소"
        elif v.tool == "lasso":
            t = "마우스로 물체 둘레를 따라 한 바퀴 그린 뒤 놓으세요  ·  Esc 취소"
        elif v.tool == "auto":
            t = "따올 물체를 네모로 감싸듯 드래그하세요 (자동으로 윤곽을 찾아요)  ·  Esc 취소"
        elif v.tool == "rect":
            t = "드래그해서 사각형으로 선택하세요  ·  Esc 취소"
        elif v.sel_rect is not None:
            t = "Ctrl+C 로 선택 영역 복사  ·  Esc 선택 해제"
        else:
            t = "L: 자유 모양 선택  ·  A: 자동 따오기  ·  Shift+드래그: 사각형  ·  Ctrl+C 복사  ·  Ctrl+V 붙여넣기  ·  Ctrl+Shift+A 캡처  ·  F1 도움말"
        self.lbl_hint.setText(t)

    def _update_ui(self):
        view = self.mode == "view"
        has = self.image is not None and view
        n = len(self.files)
        multi = n > 1 and has
        self.btn_prev.setVisible(False)  # 마우스를 가장자리에 올릴 때만 보임 (nav_hover)
        self.btn_next.setVisible(False)
        picked = bool(self.browser.first_selected_image())
        self.a_slide.setEnabled(multi if view else self.browser.grid.count() > 1)
        for a in (self.a_zin, self.a_zout, self.a_orig, self.a_fit):
            a.setEnabled(has)
        for a in (self.a_prev, self.a_next, self.a_home, self.a_end, self.a_undo):
            a.setEnabled(view)
        self.a_enter.setEnabled(self.viewer.erasing or self.viewer.float_item is not None)
        for a in (self.a_left, self.a_right):
            a.setEnabled(has or (not view and picked))
        self.a_copy.setEnabled(has or not view)
        self.a_big.setEnabled(picked or self.image is not None)
        for a in (self.a_del, self.a_ren):
            a.setEnabled((has and bool(self.path) and os.path.exists(self.path or "")) if view
                         else bool(self.browser.selected_paths()))
        for b in self.ai_buttons:
            b.setEnabled(has or (not view and picked))
        self.stage.relayout()
        for w in (self.lbl_pos, self.lbl_d, self.lbl_rgb):
            w.setVisible(view and self.a_pixel.isChecked())
        self.lbl_zoom.setVisible(view)
        if not view:
            dim, sel, total = self.browser.status()
            self.setWindowTitle(f"{APP_NAME} - [{os.path.basename(self.browser.folder) or self.browser.folder}]")
            self.lbl_idx.setText(dim)
            self.lbl_dim.setText(sel)
            self.lbl_size.setText(total)
            return
        if not has:
            self.setWindowTitle(APP_NAME)
            return
        name = os.path.basename(self.path) if self.path else "이름 없음"
        self.setWindowTitle(f"{APP_NAME} - {name}{' *' if self.modified else ''}")
        self.lbl_idx.setText(f"{self.index + 1} / {n}" if self.path and n else "1 / 1")
        self.lbl_dim.setText(f"{self.image.width()} x {self.image.height()} x {32 if self.has_alpha else 24}")
        if self.path and os.path.exists(self.path) and not self.modified:
            self.lbl_size.setText(fmt_size(os.path.getsize(self.path)))
        else:
            self.lbl_size.setText("편집됨" if self.modified else "")
        self.lbl_zoom.setText(f"{round(self.viewer.zoom * 100)}%")

    def on_hover(self, x, y):
        self.lbl_pos.setText(f"X : {x}, Y : {y}, W : 0, H : 0")
        if self.image:
            c = self.image.pixelColor(x, y)
            self.lbl_rgb.setText(f"{c.red():03d}, {c.green():03d}, {c.blue():03d}")

    # ---------------------------------------------------------- 편집 공통
    def apply_edit(self, img, alpha=None):
        self.history.append((self.image, self.has_alpha))
        self.history = self.history[-8:]
        if alpha is not None:
            self.has_alpha = alpha
        if not self.has_alpha:
            img = img.convertToFormat(QImage.Format.Format_RGB32)
        self.image = img
        self.modified = True
        self.viewer.set_image(img, keep_view=True, checker=self.has_alpha)
        self.update_ui()

    def undo(self):
        if self.viewer.erasing:
            return
        if self.history:
            self.image, self.has_alpha = self.history.pop()
            self.modified = bool(self.history)
            self.viewer.set_image(self.image, keep_view=True, checker=self.has_alpha)
            self.update_ui()

    def revert(self):
        if self.image is not None and self.orig_image is not None and self.modified:
            self.history = []
            self.image = self.orig_image
            self.has_alpha = self.orig_image.hasAlphaChannel() and self.orig_image.format() == QImage.Format.Format_ARGB32
            self.modified = False
            self.viewer.set_image(self.image, checker=self.has_alpha)
            self.update_ui()

    def rotate(self, deg):
        if not self.ensure_view():
            return
        if self.image is not None and not self.viewer.erasing:
            self.apply_edit(self.image.transformed(QTransform().rotate(deg), Qt.TransformationMode.SmoothTransformation))
            self.viewer.fit(False)

    def edit_img(self, fn):
        if self.image is not None and not self.viewer.erasing:
            self.apply_edit(fn(self.image))

    def edit_np(self, fn):
        if self.image is not None and not self.viewer.erasing:
            self.apply_edit(bgra_to_qimage(fn(qimage_to_bgra(self.image))))

    @staticmethod
    def adjust(b, alpha, beta):
        out = b.copy()
        out[:, :, :3] = np.clip(b[:, :, :3].astype(np.float32) * alpha + beta, 0, 255).astype(np.uint8)
        return out

    @staticmethod
    def sharpen(b):
        import cv2
        out = b.copy()
        blur = cv2.GaussianBlur(b[:, :, :3], (0, 0), 1.5)
        out[:, :, :3] = cv2.addWeighted(b[:, :, :3], 1.8, blur, -0.8, 0)
        return out

    # ---------------------------------------------------------- 파일 작업
    def copy_image(self):
        if self.mode == "list":
            return self.browser.copy()
        if self.image is not None:
            r = self.viewer.sel_rect
            if r is not None:
                piece = self.image.copy(r)
                if self.viewer.sel_mask is not None:  # 자유 모양/자동 선택은 모양 밖을 투명하게
                    piece = piece.convertToFormat(QImage.Format.Format_ARGB32)
                    piece.setAlphaChannel(self.viewer.sel_mask)
                QApplication.clipboard().setImage(piece)
                self.statusBar().showMessage("선택 영역을 복사했습니다. 다른 사진에서 Ctrl+V 로 붙일 수 있습니다.", 3000)
                return
            QApplication.clipboard().setImage(self.image)
            self.statusBar().showMessage("클립보드에 복사했습니다.", 2000)

    def delete_file(self):
        if self.mode == "list":
            return self.browser.delete()
        if not self.path or not os.path.exists(self.path):
            return
        r = QMessageBox.question(self, "삭제", f"'{os.path.basename(self.path)}' 파일을 휴지통으로 보낼까요?")
        if r != QMessageBox.StandardButton.Yes:
            return
        if not QFile.moveToTrash(self.path):
            QMessageBox.warning(self, "삭제", "삭제하지 못했습니다.")
            return
        self.modified = False
        del self.files[self.index]
        if not self.files:
            self.index, self.path, self.image = -1, None, None
            self.viewer.clear()
            self.update_ui()
            return
        self.show_index(min(self.index, len(self.files) - 1))

    def rename_file(self):
        if self.mode == "list":
            return self.browser.rename()
        if not self.path:
            return
        stem, ext = os.path.splitext(os.path.basename(self.path))
        new, ok = QInputDialog.getText(self, "이름변경", "새 파일 이름:", text=stem)
        if not ok or not new.strip() or new == stem:
            return
        dst = os.path.join(os.path.dirname(self.path), new.strip() + ext)
        if os.path.exists(dst):
            QMessageBox.warning(self, "이름변경", "같은 이름의 파일이 이미 있습니다.")
            return
        try:
            os.rename(self.path, dst)
        except OSError as e:
            QMessageBox.warning(self, "이름변경", str(e))
            return
        self.files[self.index] = self.path = dst
        self.update_ui()

    def save_as(self, ext=None):
        if self.image is None:
            return False
        base = os.path.splitext(os.path.basename(self.path))[0] if self.path else "capture"
        d = os.path.dirname(self.path) if self.path else os.path.expanduser("~/Pictures")
        suffix = "_edit" if self.modified else ""
        default = os.path.join(d, base + suffix + (ext or (".png" if self.has_alpha or not self.path else ".jpg")))
        p, _ = QFileDialog.getSaveFileName(self, "저장", default,
                                           "PNG (*.png);;JPEG (*.jpg *.jpeg);;WebP (*.webp);;BMP (*.bmp)")
        if not p:
            return False
        img = self.image
        if p.lower().endswith((".jpg", ".jpeg", ".bmp")) and img.hasAlphaChannel():
            bg = QImage(img.size(), QImage.Format.Format_RGB32)
            bg.fill(QColor("white"))
            qp = QPainter(bg)
            qp.drawImage(0, 0, img)
            qp.end()
            img = bg
        if not img.save(p, quality=95):
            QMessageBox.warning(self, "저장", "저장하지 못했습니다.")
            return False
        self.modified = False
        self.files_reload_to(p)
        return True

    def files_reload_to(self, p):
        folder = os.path.dirname(p)
        self.files = sorted((os.path.join(folder, f) for f in os.listdir(folder)
                             if "." in f and f.rsplit(".", 1)[-1].lower() in EXTS),
                            key=lambda x: natural_key(os.path.basename(x)))
        keep = self.image, self.has_alpha
        i = [os.path.normcase(f) for f in self.files].index(os.path.normcase(os.path.abspath(p)))
        self.index, self.path = i, self.files[i]
        self.image, self.has_alpha = keep
        self.history = []
        self.orig_image = self.image
        self.update_ui()

    def reveal(self):
        if self.path:
            os.startfile(os.path.dirname(self.path))

    def show_info(self):
        if self.image is None:
            return
        lines = [f"이름: {os.path.basename(self.path) if self.path else '(저장 안 됨)'}",
                 f"크기: {self.image.width()} x {self.image.height()}"]
        if self.path and os.path.exists(self.path):
            fi = QFileInfo(self.path)
            lines += [f"경로: {self.path}", f"용량: {fi.size() / 1048576:.2f} MB",
                      f"수정한 날짜: {fi.lastModified().toString('yyyy-MM-dd HH:mm:ss')}"]
        QMessageBox.information(self, "파일 정보", "\n".join(lines))

    # ---------------------------------------------------------- 오른쪽 클릭 메뉴
    def show_context_menu(self, pos):
        if self.image is None or self.viewer.erasing:
            return
        m = QMenu(self)
        m.setStyleSheet(self.MENU_STYLE)

        def item(text, key, fn, checked=None, enabled=True):
            a = m.addAction(f"{text}\t{key}" if key else text)
            if checked is not None:
                a.setCheckable(True)
                a.setChecked(checked)
            a.setEnabled(enabled)
            a.triggered.connect(lambda checked=False: fn())
            return a

        item("전체화면(X)", "Alt+Enter", self.toggle_full)
        item("연속보기(S)", "", self.a_slide.trigger, self.a_slide.isChecked(), len(self.files) > 1)
        m.addSeparator()
        item("이미지를 부드럽게(M)", "", self.toggle_smooth, self.viewer.smooth)
        sub = m.addMenu("이미지 배치(D)")
        sub.setStyleSheet(self.MENU_STYLE)
        cur = {"shrink": 0, "fit": 1, None: 2}.get(self.viewer.fit_mode, 2)
        for i, (text, fn) in enumerate((("창에 맞추기 (큰 사진만 축소)", lambda: self.viewer.fit(False)),
                                        ("창에 맞추기 (확대 포함)", lambda: self.viewer.fit(True)),
                                        ("원본 크기", lambda: self.viewer.set_zoom(1.0, True)))):
            x = sub.addAction(text)
            x.setCheckable(True)
            x.setChecked(i == cur)
            x.triggered.connect(lambda checked=False, f=fn: f())
        m.addSeparator()
        item("클립보드에 복사(C)", "Ctrl+C", self.copy_image)
        item("다른 이름으로 저장(U)", "Ctrl+S", self.save_as)
        m.addSeparator()
        item("회전하기(T)", "Ctrl+T", self.rotate_dialog)
        item("크기변경(R)", "Ctrl+R", self.resize_dialog)
        item("포맷변환(E)", "Ctrl+E", self.convert_dialog)
        m.addSeparator()
        item("인쇄하기(P)", "Ctrl+P", self.print_image)
        item("픽셀정보(Q)", "Alt+P", self.a_pixel.trigger, self.a_pixel.isChecked())
        item("카메라 정보(I)", "F12", self.camera_info)
        item("파일 속성(Z)", "", self.file_properties)
        m.exec(pos)

    def rotate_dialog(self):
        if not self.ensure_view():
            return
        items = ["시계 방향 90°", "반시계 방향 90°", "180°", "좌우 반전", "상하 반전"]
        t, ok = QInputDialog.getItem(self, "회전하기", "변환 방법:", items, 0, False)
        if not ok:
            return
        i = items.index(t)
        if i < 3:
            self.rotate((90, -90, 180)[i])
        else:
            self.edit_img(lambda im: im.mirrored(i == 3, i == 4))

    def resize_dialog(self):
        if not self.ensure_view():
            return
        W, H = self.image.width(), self.image.height()
        dlg = QDialog(self)
        dlg.setWindowTitle("크기변경")
        form = QFormLayout(dlg)
        w, h = QSpinBox(), QSpinBox()
        for sp, v in ((w, W), (h, H)):
            sp.setRange(1, 30000)
            sp.setValue(v)
        keep = QCheckBox("가로세로 비율 유지")
        keep.setChecked(True)

        def on_w(v):
            if keep.isChecked():
                h.blockSignals(True)
                h.setValue(max(1, round(v * H / W)))
                h.blockSignals(False)

        def on_h(v):
            if keep.isChecked():
                w.blockSignals(True)
                w.setValue(max(1, round(v * W / H)))
                w.blockSignals(False)

        w.valueChanged.connect(on_w)
        h.valueChanged.connect(on_h)
        form.addRow("가로(px)", w)
        form.addRow("세로(px)", h)
        form.addRow(keep)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.DialogCode.Accepted and (w.value(), h.value()) != (W, H):
            self.apply_edit(self.image.scaled(w.value(), h.value(), Qt.AspectRatioMode.IgnoreAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))
            self.viewer.fit(False)

    def convert_dialog(self):
        if not self.ensure_view():
            return
        fmts = ["PNG", "JPG", "BMP", "WebP", "TIFF"]
        t, ok = QInputDialog.getItem(self, "포맷변환", "저장할 형식:", fmts, 1, False)
        if ok:
            self.save_as("." + t.lower())

    def batch_edit(self):
        if self.mode == "list":
            files = [p for p in self.browser.selected_paths() if os.path.isfile(p)] or self.browser.image_files()
            folder = self.browser.folder
        else:
            files, folder = list(self.files), os.path.dirname(self.path or "")
        if not files or not folder:
            return
        opts = ["가로 1920px로 줄이기", "가로 1280px로 줄이기", "크기 50%로 줄이기", "JPG로 변환", "PNG로 변환"]
        t, ok = QInputDialog.getItem(self, "일괄편집", f"{len(files)}개 파일을 '일괄편집' 폴더에 저장합니다.\n작업:",
                                     opts, 0, False)
        if not ok:
            return
        out = os.path.join(folder, "일괄편집")
        os.makedirs(out, exist_ok=True)
        i = opts.index(t)
        for f in files:
            img, alpha = self.read_image(f)
            if img is None:
                continue
            if i < 2 and img.width() > (1920, 1280)[i]:
                img = img.scaledToWidth((1920, 1280)[i], Qt.TransformationMode.SmoothTransformation)
            elif i == 2:
                img = img.scaledToWidth(max(1, img.width() // 2), Qt.TransformationMode.SmoothTransformation)
            ext = ".png" if i == 4 else ".jpg" if i == 3 else os.path.splitext(f)[1]
            if ext.lower() in (".jpg", ".jpeg") and img.hasAlphaChannel():
                bg = QImage(img.size(), QImage.Format.Format_RGB32)
                bg.fill(QColor("white"))
                qp = QPainter(bg)
                qp.drawImage(0, 0, img)
                qp.end()
                img = bg
            img.save(os.path.join(out, os.path.splitext(os.path.basename(f))[0] + ext), quality=95)
        QMessageBox.information(self, "일괄편집", f"완료했습니다.\n{out}")

    def camera_info(self):
        path = self.path if self.mode == "view" else self.browser.first_selected_image()
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "카메라 정보", "사진을 선택해 주세요.")
            return
        from PIL import ExifTags, Image
        lines = []
        try:
            ex = Image.open(path).getexif()
            data = dict(ex)
            try:
                data.update(ex.get_ifd(0x8769))
            except Exception:  # noqa
                pass
            for k, v in data.items():
                if not isinstance(v, (bytes, bytearray)):
                    lines.append(f"{ExifTags.TAGS.get(k, k)}: {v}")
        except Exception:  # noqa
            pass
        dlg = QDialog(self)
        dlg.setWindowTitle("카메라 정보")
        dlg.resize(460, 380)
        lay = QVBoxLayout(dlg)
        box = QPlainTextEdit("\n".join(lines) or "이 사진에는 카메라 정보가 없습니다.")
        box.setReadOnly(True)
        lay.addWidget(box)
        dlg.exec()

    def set_global_hotkey(self, on):
        """프로그램이 켜져 있으면 어느 프로그램에서든 Ctrl+Shift+A 로 캡처. 성공하면 True."""
        user32 = ctypes.windll.user32
        user32.UnregisterHotKey(None, HOTKEY_ID)
        if not on:
            return True
        if self._hk_filter is None:
            self._hk_filter = HotkeyFilter(self.capture)
            QApplication.instance().installNativeEventFilter(self._hk_filter)
        # MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT
        return bool(user32.RegisterHotKey(None, HOTKEY_ID, 0x0002 | 0x0004 | 0x4000, ord("A")))

    def show_help(self):
        QMessageBox.information(self, "도움말", "←/→ : 이전/다음 사진     X : 전체화면     S : 연속보기\n"
                                "M : 이미지를 부드럽게     D : 이미지 배치     Ctrl+P : 인쇄\n"
                                "Ctrl+T : 회전하기     Ctrl+R : 크기변경     Ctrl+E : 포맷변환\n"
                                "F3 : 일괄편집     F12 : 카메라 정보     Alt+P : 픽셀정보\n"
                                "위쪽 [선택] 메뉴 : 사각형 / 자유 모양(L) / 자동 따오기(A)\n"
                                "Shift+드래그 : 사각형 선택     Ctrl+C : 복사     Ctrl+V : 붙여넣기(끌어서 옮기고 휠로 크기 조절, Enter)\n"
                                "Ctrl+L : 목록보기     F4 : 환경설정     Ctrl+Z : 실행 취소")

    def show_about(self):
        QMessageBox.information(self, "제품정보", f"{APP_NAME} 1.0\n사진 보기와 AI 편집 도구\nhttps://github.com/skmgod/my-photo-viewer")

    def prefs_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("환경설정")
        form = QFormLayout(dlg)
        sec = QSpinBox()
        sec.setRange(1, 60)
        sec.setValue(int(self.cfg.value("slide_sec", 3)))
        smooth = QCheckBox("이미지를 부드럽게 표시")
        smooth.setChecked(self.viewer.smooth)
        form.addRow("연속보기 간격(초)", sec)
        form.addRow(smooth)
        gcap = QCheckBox("다른 프로그램을 쓰는 중에도 Ctrl+Shift+A 로 캡처")
        gcap.setChecked(self.cfg.value("global_cap", False, type=bool))
        form.addRow(gcap)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg.setValue("slide_sec", sec.value())
            self.cfg.setValue("smooth", smooth.isChecked())
            if not self.set_global_hotkey(gcap.isChecked()):
                QMessageBox.warning(self, "환경설정", "다른 프로그램이 이미 Ctrl+Shift+A 를 쓰고 있어 등록하지 못했습니다.")
                gcap.setChecked(False)
            self.cfg.setValue("global_cap", gcap.isChecked())
            self.slide.setInterval(sec.value() * 1000)
            if smooth.isChecked() != self.viewer.smooth:
                self.toggle_smooth()

    def toggle_smooth(self):
        self.viewer.smooth = not self.viewer.smooth
        self.a_smooth.setChecked(self.viewer.smooth)
        self.viewer.apply_smooth()

    def cycle_arrange(self):
        order = [lambda: self.viewer.fit(False), lambda: self.viewer.fit(True),
                 lambda: self.viewer.set_zoom(1.0, True)]
        cur = {"shrink": 0, "fit": 1, None: 2}.get(self.viewer.fit_mode, 2)
        order[(cur + 1) % 3]()

    def print_image(self):
        if self.image is None:
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dlg = QPrintDialog(printer, self)
        dlg.setWindowTitle("인쇄하기")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        p = QPainter(printer)
        rect = printer.pageRect(QPrinter.Unit.DevicePixel).toRect()
        img = self.image
        size = img.size().scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatio)
        x = rect.x() + (rect.width() - size.width()) // 2
        y = rect.y() + (rect.height() - size.height()) // 2
        p.drawImage(QRectF(x, y, size.width(), size.height()), img)
        p.end()

    def file_properties(self):
        if not self.path or not os.path.exists(self.path):
            self.show_info()
            return

        class SEI(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR),
                        ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                        ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
        info = SEI()
        info.cbSize = ctypes.sizeof(SEI)
        info.fMask = 0x0000000C  # SEE_MASK_INVOKEIDLIST
        info.lpVerb = "properties"
        info.lpFile = os.path.normpath(self.path)
        info.nShow = 5
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
            self.show_info()

    # ---------------------------------------------------------- 캡처
    def capture(self):
        if self.viewer.erasing:
            return
        self.hide()
        QTimer.singleShot(350, self._grab)

    def _grab(self):
        pm = QApplication.primaryScreen().grabWindow(0)
        self.overlay = CaptureOverlay(pm)
        self.overlay.captured.connect(self._captured)
        self.overlay.cancelled.connect(self.show_restored)

    def _captured(self, img):
        self.show_restored()
        if not self.confirm_discard():
            return
        self.path, self.files, self.index = None, [], -1
        self.set_mode("view")
        self.set_loaded(img.convertToFormat(QImage.Format.Format_RGB32), False)
        self.modified = True
        self.update_ui()

    def show_restored(self):
        self.show()
        self.activateWindow()

    # ---------------------------------------------------------- AI
    def run_task(self, label, fn, on_done, determinate=False):
        if self.image is None:
            return
        dlg = QProgressDialog(label, None, 0, 100 if determinate else 0, self)
        dlg.setWindowTitle(APP_NAME)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setCancelButton(None)
        dlg.setMinimumWidth(360)
        dlg.show()
        self.progress = dlg
        task = Task(fn)
        self.tasks.append(task)

        def finish():
            dlg.close()
            self.tasks.remove(task)

        def ok(res):
            finish()
            on_done(res)

        def bad(msg):
            finish()
            QMessageBox.warning(self, APP_NAME, f"작업에 실패했습니다.\n\n{msg}")

        t0 = time.time()

        def on_prog(v):
            if determinate:
                dlg.setValue(v)
                dlg.setLabelText(f"{label}\n{v}% · 경과 {int(time.time() - t0)}초")

        task.signals.prog.connect(on_prog)
        task.signals.done.connect(ok)
        task.signals.fail.connect(bad)
        QThreadPool.globalInstance().start(task)

    def ai_enhance(self):
        if not self.ensure_view():
            return
        arr = qimage_to_bgra(self.image)
        self.run_task("AI 화질 개선 중입니다...", lambda p: ai_tools.enhance(arr, p),
                      lambda r: (self.apply_edit(bgra_to_qimage(r)), self.viewer.fit(False)), True)

    def ai_bg(self):
        if not self.ensure_view():
            return
        arr = qimage_to_bgra(self.image)
        self.run_task("AI 배경 제거 중입니다...\n(처음 한 번은 AI 모델을 내려받느라 오래 걸립니다)",
                      lambda p: ai_tools.remove_background(arr, p),
                      lambda r: self.apply_edit(bgra_to_qimage(r), alpha=True))

    def ai_face(self):
        if not self.ensure_view():
            return
        arr = qimage_to_bgra(self.image)

        def done(res):
            out, n = res
            if n == 0:
                QMessageBox.information(self, APP_NAME, "얼굴을 찾지 못했습니다.")
            else:
                self.apply_edit(bgra_to_qimage(out))
                self.statusBar().showMessage(f"얼굴 {n}개에 모자이크를 적용했습니다.", 4000)

        self.run_task("AI 얼굴을 찾는 중입니다...", lambda p: ai_tools.mosaic_faces(arr, p), done)

    def ai_ocr(self):
        if not self.ensure_view():
            return
        arr = qimage_to_bgra(self.image)
        self.run_task("AI 텍스트를 추출하는 중입니다...", lambda p: ai_tools.extract_text(arr, p), self.show_text)

    def show_text(self, text):
        dlg = QDialog(self)
        dlg.setWindowTitle("AI 텍스트 추출")
        dlg.resize(560, 420)
        lay = QVBoxLayout(dlg)
        box = QPlainTextEdit(text or "")
        box.setPlaceholderText("추출된 텍스트가 없습니다.")
        box.setFont(QFont("Malgun Gothic", 10))
        lay.addWidget(box)
        row = QHBoxLayout()
        row.addStretch()
        cp = QPushButton("전체 복사")
        cp.clicked.connect(lambda: (QApplication.clipboard().setText(box.toPlainText()),
                                    self.statusBar().showMessage("텍스트를 복사했습니다.", 2000)))
        cl = QPushButton("닫기")
        cl.clicked.connect(dlg.accept)
        row.addWidget(cp)
        row.addWidget(cl)
        lay.addLayout(row)
        dlg.exec()

    def ai_erase(self):
        if not self.ensure_view():
            return
        if self.viewer.erasing:
            return
        size = max(12, self.image.width() // 60)
        self.sld.blockSignals(True)
        self.sld.setValue(min(300, size))
        self.sld.blockSignals(False)
        self.slide.stop()
        self.a_slide.setChecked(False)
        self.viewer.begin_erase(self.sld.value())
        self.erase_panel.show()
        self.erase_panel.raise_()
        self.update_ui()

    def cancel_erase(self):
        self.viewer.end_erase()
        self.erase_panel.hide()
        self.update_ui()

    def apply_erase(self):
        if not self.viewer.erasing:
            return
        if not self.viewer.strokes:
            self.cancel_erase()
            return
        mask = self.viewer.mask_array()
        arr = qimage_to_bgra(self.image)
        self.viewer.end_erase()
        self.erase_panel.hide()
        self.run_task("AI 지우개 적용 중입니다...", lambda p: ai_tools.inpaint(arr, mask, p),
                      lambda r: self.apply_edit(bgra_to_qimage(r)))

    # ---------------------------------------------------------- 이벤트
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if u.isLocalFile():
                self.open_path(u.toLocalFile())
                break

    def closeEvent(self, e):
        if self.confirm_discard():
            e.accept()
        else:
            e.ignore()


def _test_mask():
    import cv2
    m = np.zeros((300, 300), np.uint8)
    cv2.circle(m, (150, 150), 40, 255, -1)  # 큰 영역이라 주변 무늬 복사 경로를 탄다
    return m


def selftest(out_path):
    """빌드된 exe에서 AI 기능이 모두 로드되는지 확인 (--selftest 결과파일)"""
    res = []
    arr = np.full((300, 300, 4), 200, np.uint8)
    for name, fn in (("enhance", lambda: ai_tools.enhance(arr)), ("bg", lambda: ai_tools.remove_background(arr)),
                     ("ocr", lambda: ai_tools.extract_text(arr)), ("face", lambda: ai_tools.mosaic_faces(arr)),
                     ("inpaint", lambda: ai_tools.inpaint(arr, _test_mask())),
                     ("cutout", lambda: ai_tools.auto_cutout(arr, (20, 20, 260, 260)))):
        try:
            fn()
            res.append(f"{name}: OK")
        except Exception as e:  # noqa
            res.append(f"{name}: FAIL {e!r}")
    open(out_path, "w", encoding="utf-8").write("\n".join(res))


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        return selftest(sys.argv[2])
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setFont(QFont("Malgun Gothic", 9))
    w = MainWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
