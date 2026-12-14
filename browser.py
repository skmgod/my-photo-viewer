"""목록보기 화면 (알씨 스타일): 폴더 트리 + 썸네일 목록 + 미리보기 창"""
import os
import shutil
import time

from PySide6.QtCore import QDir, QFile, QFileInfo, QMimeData, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFileIconProvider, QFileSystemModel, QHeaderView,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QSlider, QSplitter, QToolButton,
                               QTreeView, QVBoxLayout, QWidget)

SORTS = ("이름", "종류", "크기", "날짜")
VIEWS = ("preview", "large", "icon", "simple", "detail", "film")
THUMB_MAX = 256

STYLE = """
QWidget{font-family:'Malgun Gothic';font-size:9pt;color:#222;}
QLineEdit{border:1px solid #c9c9c9;background:white;padding:2px 4px;}
QToolButton{border:1px solid transparent;border-radius:3px;padding:2px 6px;}
QToolButton:hover{background:#eef3fb;border-color:#d6e2f5;}
QToolButton:disabled{color:#bbb;}
QListWidget{border:none;background:white;}
QTreeView{border:none;}
QListWidget::item{border:1px solid #e6e6e6;border-radius:4px;background:#f7f7f7;margin:3px;}
QListWidget::item:selected{background:#dce9fb;border-color:#6aa0e8;color:#111;}
QSplitter::handle{background:#e3e3e3;}
"""


def fmt_size(n):
    return f"{n / 1024:.2f}KB" if n < 1048576 else f"{n / 1048576:.2f}MB"


def _hidden(path):
    try:
        return bool(os.stat(path).st_file_attributes & 6)  # hidden | system
    except (OSError, AttributeError):
        return False


class BrowserPage(QWidget):
    openImage = Signal(str)
    selectionChanged = Signal()

    def __init__(self, exts, natural_key):
        super().__init__()
        self.exts, self.natural_key = exts, natural_key
        self.folder = ""
        self.view_mode = "preview"
        self.px = 128
        self.sort, self.desc = "이름", False
        self._back, self._fwd = [], []
        self._gen = 0
        self._cut = []
        self._syncing = False
        self.setStyleSheet(STYLE)

        # --- 주소 표시줄
        def nav(text, tip):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            return b

        self.b_back, self.b_fwd, self.b_up = nav("←", "뒤로"), nav("→", "앞으로"), nav("↑", "위로")
        self.b_back.clicked.connect(self.go_back)
        self.b_fwd.clicked.connect(self.go_fwd)
        self.b_up.clicked.connect(self.go_up)
        self.addr = QLineEdit()
        self.addr.returnPressed.connect(lambda: self.set_folder(self.addr.text()))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(64, THUMB_MAX)
        self.slider.setValue(self.px)
        self.slider.setFixedWidth(110)
        self.slider.valueChanged.connect(self._slider)
        bar = QHBoxLayout()
        bar.setContentsMargins(8, 4, 8, 4)
        for w in (self.b_back, self.b_fwd, self.b_up, QLabel("주소(D)"), self.addr):
            bar.addWidget(w)
        bar.addWidget(QLabel("−"))
        bar.addWidget(self.slider)
        bar.addWidget(QLabel("+"))
        bar.setStretch(4, 1)
        barw = QWidget()
        barw.setLayout(bar)
        barw.setStyleSheet("QWidget{background:#f7f7f7;}")

        # --- 폴더 트리
        self.model = QFileSystemModel()
        self.model.setFilter(QDir.Filter.Dirs | QDir.Filter.Drives | QDir.Filter.NoDotAndDotDot)
        self.model.setRootPath("")
        self.tree = QTreeView()
        self.tree.setModel(self.model)
        for c in (1, 2, 3):
            self.tree.hideColumn(c)
        self.tree.setHeaderHidden(True)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.clicked.connect(lambda i: self.set_folder(self.model.filePath(i), sync_tree=False))

        # --- 썸네일 목록
        self.grid = QListWidget()
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.grid.setMovement(QListWidget.Movement.Static)
        self.grid.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.grid.setWordWrap(True)
        self.grid.itemActivated.connect(self._activated)
        self.grid.itemSelectionChanged.connect(self._selected)

        # --- 미리보기 창
        self.pv_img = QLabel("미리 볼 파일을\n선택하세요.")
        self.pv_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pv_img.setMinimumSize(120, 120)
        self.pv_img.setStyleSheet("color:#999;")
        self.pv_name = QLabel("")
        self.pv_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pv_name.setStyleSheet("border-top:1px solid #ddd;padding:4px;")
        pv = QVBoxLayout()
        pv.setContentsMargins(0, 0, 0, 0)
        head = QLabel("미리보기")
        head.setStyleSheet("border-bottom:1px solid #ddd;padding:3px 8px;")
        pv.addWidget(head)
        pv.addWidget(self.pv_img, 1)
        pv.addWidget(self.pv_name)
        self.preview = QWidget()
        self.preview.setLayout(pv)

        self.split = QSplitter()
        for w in (self.tree, self.grid, self.preview):
            self.split.addWidget(w)
        self.split.setSizes([190, 800, 260])
        self.split.setStretchFactor(1, 1)
        self.split.setChildrenCollapsible(False)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(barw)
        lay.addWidget(self.split, 1)

    # ------------------------------------------------------------ 이동
    def set_folder(self, path, push=True, select=None, sync_tree=True):
        path = os.path.normpath(path) if path else ""
        if not path or not os.path.isdir(path):
            self.addr.setText(self.folder)
            return
        if push and self.folder and os.path.normcase(path) != os.path.normcase(self.folder):
            self._back.append(self.folder)
            self._fwd.clear()
        self.folder = path
        self.addr.setText(path)
        if sync_tree:
            self._sync_tree()
        self.reload(select)
        self._nav_state()

    def _nav_state(self):
        self.b_back.setEnabled(bool(self._back))
        self.b_fwd.setEnabled(bool(self._fwd))
        self.b_up.setEnabled(os.path.dirname(self.folder) != self.folder)

    def go_back(self):
        if self._back:
            self._fwd.append(self.folder)
            self.set_folder(self._back.pop(), push=False)

    def go_fwd(self):
        if self._fwd:
            self._back.append(self.folder)
            self.set_folder(self._fwd.pop(), push=False)

    def go_up(self):
        parent = os.path.dirname(self.folder)
        if parent != self.folder:
            self.set_folder(parent, select=self.folder)

    def _sync_tree(self):
        idx = self.model.index(self.folder)
        p = idx.parent()
        while p.isValid():
            self.tree.expand(p)
            p = p.parent()
        self.tree.setCurrentIndex(idx)
        for ms in (300, 1500):  # 폴더 로딩이 끝난 뒤 현재 폴더가 보이도록 다시 스크롤
            QTimer.singleShot(ms, self._scroll_tree)

    def _scroll_tree(self):
        self.tree.scrollTo(self.model.index(self.folder), QAbstractItemView.ScrollHint.PositionAtCenter)
        self.tree.viewport().update()

    # ------------------------------------------------------------ 목록
    def _sort_key(self, p):
        if self.sort == "크기":
            return os.path.getsize(p)
        if self.sort == "날짜":
            return os.path.getmtime(p)
        if self.sort == "종류":
            return (os.path.splitext(p)[1].lower(), self.natural_key(os.path.basename(p)))
        return self.natural_key(os.path.basename(p))

    def reload(self, select=None):
        self._gen += 1
        gen = self._gen
        self.grid.clear()
        try:
            names = os.listdir(self.folder)
        except OSError:
            names = []
        dirs, imgs = [], []
        for n in names:
            p = os.path.join(self.folder, n)
            if _hidden(p):
                continue
            if os.path.isdir(p):
                dirs.append(p)
            elif "." in n and n.rsplit(".", 1)[-1].lower() in self.exts:
                imgs.append(p)
        dirs.sort(key=lambda p: self.natural_key(os.path.basename(p)))
        try:
            imgs.sort(key=self._sort_key, reverse=self.desc)
        except OSError:
            pass

        folder_icon = QFileIconProvider().icon(QFileIconProvider.IconType.Folder)
        detail = self.view_mode == "detail"
        entries = []
        if os.path.dirname(self.folder) != self.folder:
            entries.append((os.path.dirname(self.folder), "..", "up"))
        entries += [(p, os.path.basename(p), "dir") for p in dirs]
        entries += [(p, os.path.basename(p), "img") for p in imgs]
        self._img_rows = []
        for row, (p, name, kind) in enumerate(entries):
            text = name
            if detail and kind == "img":
                sz = QImageReader(p).size()
                dim = f"{sz.width()} x {sz.height()}" if sz.isValid() else ""
                text = (f"{name}    {dim}    {fmt_size(os.path.getsize(p))}    "
                        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(p)))}")
            it = QListWidgetItem(folder_icon if kind != "img" else QIcon(self._blank()), text)
            it.setData(Qt.ItemDataRole.UserRole, p)
            it.setData(Qt.ItemDataRole.UserRole + 1, kind)
            it.setToolTip(name)
            self.grid.addItem(it)
            if kind == "img":
                self._img_rows.append(row)
            if select and os.path.normcase(p) == os.path.normcase(select):
                it.setSelected(True)
                self.grid.setCurrentItem(it)
        self.apply_view()
        self._load_thumbs(gen, 0)
        self._selected()

    @staticmethod
    def _blank():
        pm = QPixmap(64, 64)
        pm.fill(QColor("#e9e9e9"))
        return pm

    def _load_thumbs(self, gen, start):
        if gen != self._gen:
            return
        for row in self._img_rows[start:start + 6]:
            it = self.grid.item(row)
            r = QImageReader(it.data(Qt.ItemDataRole.UserRole))
            r.setAutoTransform(True)
            sz = r.size()
            if sz.isValid():
                r.setScaledSize(sz.scaled(THUMB_MAX, THUMB_MAX, Qt.AspectRatioMode.KeepAspectRatio))
            im = r.read()
            if not im.isNull():
                it.setIcon(QIcon(QPixmap.fromImage(im)))
        if start + 6 < len(self._img_rows):
            QTimer.singleShot(5, lambda: self._load_thumbs(gen, start + 6))

    def set_view(self, mode):
        rebuild = (mode == "detail") != (self.view_mode == "detail")
        self.view_mode = mode
        if rebuild:
            sel = self.selected_paths()
            self.reload(sel[0] if sel else None)
        else:
            self.apply_view()

    def set_sort(self, key=None, desc=None):
        self.sort = key or self.sort
        self.desc = self.desc if desc is None else desc
        sel = self.selected_paths()
        self.reload(sel[0] if sel else None)

    def _slider(self, v):
        self.px = v
        if self.view_mode in ("preview", "film"):
            self.apply_view()

    def apply_view(self):
        g, m = self.grid, self.view_mode
        if m in ("simple", "detail"):
            g.setViewMode(QListWidget.ViewMode.ListMode)
            g.setIconSize(QSize(20, 20) if m == "simple" else QSize(36, 36))
            g.setGridSize(QSize())
            g.setWrapping(False)
            g.setFlow(QListWidget.Flow.TopToBottom)
            self._item_sizes(QSize())
            return
        px = {"large": 200, "icon": 96}.get(m, self.px)
        g.setViewMode(QListWidget.ViewMode.IconMode)
        g.setIconSize(QSize(px, px))
        g.setGridSize(QSize(px + 24, px + 44))
        g.setFlow(QListWidget.Flow.LeftToRight)
        g.setWrapping(m != "film")
        g.setMovement(QListWidget.Movement.Static)
        self._item_sizes(QSize(px + 16, px + 38))

    def _item_sizes(self, size):
        for r in range(self.grid.count()):
            self.grid.item(r).setSizeHint(size)

    # ------------------------------------------------------------ 선택 / 미리보기
    def selected_paths(self):
        return [i.data(Qt.ItemDataRole.UserRole) for i in self.grid.selectedItems()
                if i.data(Qt.ItemDataRole.UserRole + 1) != "up"]

    def first_selected_image(self):
        for it in self.grid.selectedItems():
            if it.data(Qt.ItemDataRole.UserRole + 1) == "img":
                return it.data(Qt.ItemDataRole.UserRole)
        return None

    def image_files(self):
        return [self.grid.item(r).data(Qt.ItemDataRole.UserRole) for r in self._img_rows]

    def _selected(self):
        sel = self.selected_paths()
        img = self.first_selected_image() if len(sel) == 1 else None
        if img:
            r = QImageReader(img)
            r.setAutoTransform(True)
            sz = r.size()
            box = self.pv_img.size()
            if sz.isValid():
                r.setScaledSize(sz.scaled(box.width() - 4, box.height() - 4, Qt.AspectRatioMode.KeepAspectRatio))
            im = r.read()
            self.pv_img.setPixmap(QPixmap.fromImage(im)) if not im.isNull() else self.pv_img.setText("")
            self.pv_name.setText(os.path.basename(img))
        else:
            self.pv_img.setPixmap(QPixmap())
            self.pv_img.setText("미리 볼 파일을\n선택하세요.")
            self.pv_name.setText("")
        self.selectionChanged.emit()

    def status(self):
        sel = self.selected_paths()
        size = sum(os.path.getsize(p) for p in sel if os.path.isfile(p))
        img = self.first_selected_image() if len(sel) == 1 else None
        dim = ""
        if img:
            sz = QImageReader(img).size()
            dim = f"{sz.width()} x {sz.height()} x 24" if sz.isValid() else ""
        total = self.grid.count() - (1 if self.grid.count() and
                                     self.grid.item(0).data(Qt.ItemDataRole.UserRole + 1) == "up" else 0)
        return dim, f"{len(sel)} 개체 선택 ({fmt_size(size)})", f"총 {total} 개체"

    def _activated(self, it):
        kind, p = it.data(Qt.ItemDataRole.UserRole + 1), it.data(Qt.ItemDataRole.UserRole)
        if kind == "img":
            self.openImage.emit(p)
        else:
            self.set_folder(p, select=self.folder if kind == "up" else None)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        QTimer.singleShot(0, self._selected)

    # ------------------------------------------------------------ 파일 작업
    def copy(self, cut=False):
        sel = self.selected_paths()
        if not sel:
            return
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(p) for p in sel])
        QApplication.clipboard().setMimeData(md)
        self._cut = sel if cut else []

    def paste(self):
        md = QApplication.clipboard().mimeData()
        if not md or not md.hasUrls():
            return
        for u in md.urls():
            src = u.toLocalFile()
            if not os.path.exists(src):
                continue
            stem, ext = os.path.splitext(os.path.basename(src))
            dst, n = os.path.join(self.folder, stem + ext), 1
            while os.path.exists(dst):
                n += 1
                dst = os.path.join(self.folder, f"{stem} ({n}){ext}")
            try:
                if src in self._cut:
                    shutil.move(src, dst)
                elif os.path.isdir(src):
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
            except OSError as e:
                QMessageBox.warning(self, "붙여넣기", str(e))
                break
        self._cut = []
        self.reload()

    def delete(self):
        sel = self.selected_paths()
        if not sel:
            return
        names = os.path.basename(sel[0]) if len(sel) == 1 else f"{len(sel)}개 항목"
        if QMessageBox.question(self, "삭제", f"'{names}'을(를) 휴지통으로 보낼까요?") != QMessageBox.StandardButton.Yes:
            return
        for p in sel:
            QFile.moveToTrash(p)
        self.reload()

    def rename(self):
        sel = self.selected_paths()
        if len(sel) != 1:
            return
        p = sel[0]
        base = os.path.basename(p)
        stem, ext = (base, "") if os.path.isdir(p) else os.path.splitext(base)
        new, ok = QInputDialog.getText(self, "이름변경", "새 이름:", text=stem)
        if not ok or not new.strip() or new == stem:
            return
        dst = os.path.join(os.path.dirname(p), new.strip() + ext)
        if os.path.exists(dst):
            QMessageBox.warning(self, "이름변경", "같은 이름이 이미 있습니다.")
            return
        try:
            os.rename(p, dst)
        except OSError as e:
            QMessageBox.warning(self, "이름변경", str(e))
            return
        self.reload(dst)
