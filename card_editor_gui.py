from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
from urllib.parse import quote_plus
import pandas as pd
import requests
from PIL import Image, ImageDraw, ImageFont
from PyQt6.QtCore import (
    QBuffer,
    QEvent,
    QIODevice,
    QObject,
    QPointF,
    QRectF,
    QRunnable,
    QSettings,
    QSize,
    QStringListModel,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QImage, QPainter, QPen, QPixmap, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import art_search
from card_gen import load_style, render_full_card, save_style
from sheet_gen import DEFAULT_LIST, available_lists, clean_list_name, import_list, list_paths

# ================= Configuration =================
IMAGES_DIR = "./images"
CROPPED_DIR = "./images_cropped"
PLAYTEST_CARDS_DIR = "./playtest_cards"
ART_SEARCH_URL = "https://pdimagearchive.org/search?q="

CARD_WIDTH = 750
CARD_HEIGHT = 1050

# Swatches offered in the colour pickers
STYLE_PRESETS = [
    ("White", "#FFFFFF"),
    ("Cream", "#F5F1E6"),
    ("Ivory", "#F8F5EA"),
    ("Newsprint", "#E9E4D4"),
    ("Kraft", "#D8C6A5"),
    ("Black", "#000000"),
    ("Soft Black", "#121418"),
    ("Navy Ink", "#0B1822"),
]

# Reusable dummy drawing context for fast text metrics
DUMMY_IMG = Image.new("RGB", (1, 1))
DUMMY_DRAW = ImageDraw.Draw(DUMMY_IMG)


def reorder_summon_typeline(typeline: str) -> str:
    """If 'summon' appears in the typeline, moves it to be the very first word."""
    if not typeline:
        return ""
    faces = typeline.split(" // ")
    cleaned_faces = []
    for face in faces:
        tokens = face.strip().split()
        match_idx = -1
        for idx, tok in enumerate(tokens):
            if tok.lower() == "summon":
                match_idx = idx
                break
        if match_idx != -1:
            tokens.pop(match_idx)
            tokens.insert(0, "Summon")
        cleaned_faces.append(" ".join(tokens))
    return " // ".join(cleaned_faces)


def get_font(family: str, size: int, bold: bool = True) -> ImageFont.ImageFont:
    font_candidates = {
        "Arial": {
            True: [
                "C:/Windows/Fonts/arialbd.ttf",
                "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                "/System/Library/Fonts/Arial Bold.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Arial_Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "arialbd.ttf",
            ],
            False: [
                "C:/Windows/Fonts/arial.ttf",
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Arial.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Arial.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                "arial.ttf",
            ],
        },
        "Times New Roman": {
            True: [
                "C:/Windows/Fonts/timesbd.ttf",
                "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
                "/System/Library/Fonts/Times Bold.ttf",
                "/Library/Fonts/Times New Roman Bold.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman_Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
                "timesbd.ttf",
            ],
            False: [
                "C:/Windows/Fonts/times.ttf",
                "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                "/System/Library/Fonts/Times.ttf",
                "/Library/Fonts/Times New Roman.ttf",
                "/usr/share/fonts/truetype/msttcorefonts/Times_New_Roman.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
                "times.ttf",
            ],
        },
    }

    candidates = font_candidates.get(family, font_candidates["Arial"])[bold]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except IOError:
                continue

    try:
        font_name = "times" if "Times" in family else "arial"
        suffix = "bd.ttf" if bold else ".ttf"
        return ImageFont.truetype(f"{font_name}{suffix}", size)
    except IOError:
        return ImageFont.load_default()


def get_safe_filename(name: str) -> str:
    sanitized = "".join(c for c in name if c.isalnum() or c in (" ", "_", "-")).strip()
    return sanitized.replace(" ", "_")


def find_source_image(card_name: str) -> str | None:
    safe = get_safe_filename(card_name)
    variants = [safe, safe.lower(), card_name, card_name.replace(" ", "_")]
    exts = [".png", ".jpg", ".jpeg", ".webp", ".PNG", ".JPG", ".JPEG"]
    for v in variants:
        for ext in exts:
            p = os.path.join(IMAGES_DIR, f"{v}{ext}")
            if os.path.exists(p):
                return p
        direct = os.path.join(IMAGES_DIR, v)
        if os.path.isfile(direct):
            return direct
    return None


def wrap_text(text: str, font: ImageFont.ImageFont, max_width: int, draw: ImageDraw.ImageDraw) -> list[str]:
    lines = []
    for para in text.split("\n"):
        if not para.strip():
            lines.append("")
            continue
        words = para.split(" ")
        current_line = []
        for word in words:
            test_line = " ".join(current_line + [word])
            bbox = draw.textbbox((0, 0), test_line, font=font)
            if bbox[2] - bbox[0] <= max_width:
                current_line.append(word)
            else:
                if current_line:
                    lines.append(" ".join(current_line))
                current_line = [word]
        if current_line:
            lines.append(" ".join(current_line))
    return lines


# ================= Smart Layout Calculation =================
def compute_smart_card_layout(row: dict) -> dict:
    """Calculates balanced, non-overlapping bounding coordinates and optimal font sizes."""
    has_pt = bool(str(row.get("Power / Toughness", "")).strip())
    name = str(row.get("Name of the card", "")).strip()
    cost = str(row.get("Mana Cost", "")).strip()
    typeline = reorder_summon_typeline(str(row.get("Typeline", "")).strip())
    oracle_text = str(row.get("Oracle Text", "")).strip()
    pt = str(row.get("Power / Toughness", "")).strip()

    # 1. Cost Box
    c_font_name = row.get("cost_font", "Arial")
    c_bold = str(row.get("cost_bold", "True")).lower() == "true"
    c_size = int(float(row.get("cost_size", 78)))
    c_font = get_font(c_font_name, c_size, bold=c_bold)
    c_bbox = DUMMY_DRAW.textbbox((0, 0), cost, font=c_font) if cost else (0, 0, 80, 60)
    c_w = c_bbox[2] - c_bbox[0]
    c_h = c_bbox[3] - c_bbox[1]
    cost_right = 705
    cost_top = 25
    cost_width = max(80, c_w + 28) if cost else 80
    cost_left = max(450, cost_right - cost_width)
    cost_bottom = cost_top + max(c_h + 32, 85)

    # 2. Name Box (Dynamic down-scaling to avoid cost box collision)
    n_font_name = row.get("name_font", "Arial")
    n_bold = str(row.get("name_bold", "True")).lower() == "true"
    name_size = int(float(row.get("name_size", 78)))
    max_name_right = cost_left - 15
    avail_name_w = max_name_right - 45 - 28

    while name_size > 36:
        n_font = get_font(n_font_name, name_size, bold=n_bold)
        n_bbox = DUMMY_DRAW.textbbox((0, 0), name, font=n_font)
        if (n_bbox[2] - n_bbox[0]) <= avail_name_w:
            break
        name_size -= 2

    n_font = get_font(n_font_name, name_size, bold=n_bold)
    n_bbox = DUMMY_DRAW.textbbox((0, 0), name, font=n_font) if name else (0, 0, 150, 60)
    n_w = n_bbox[2] - n_bbox[0]
    n_h = n_bbox[3] - n_bbox[1]
    name_left = 45
    name_top = 25
    name_right = min(max_name_right, name_left + max(120, n_w + 28))
    name_bottom = name_top + max(n_h + 32, 85)

    # 3. Typeline Box
    t_font_name = row.get("type_font", "Arial")
    t_bold = str(row.get("type_bold", "True")).lower() == "true"
    type_size = int(float(row.get("type_size", 42)))
    t_font = get_font(t_font_name, type_size, bold=t_bold)
    t_bbox = DUMMY_DRAW.textbbox((0, 0), typeline, font=t_font) if typeline else (0, 0, 160, 40)
    t_w = t_bbox[2] - t_bbox[0]
    t_h = t_bbox[3] - t_bbox[1]
    type_left = 45
    type_top = 135
    type_right = min(705, type_left + max(120, t_w + 28))
    type_bottom = type_top + max(t_h + 24, 60)

    # 4. Power / Toughness Box
    pt_left, pt_top, pt_right, pt_bottom = 560, 920, 705, 995
    if has_pt:
        pt_font_name = row.get("pt_font", "Arial")
        pt_bold = str(row.get("pt_bold", "True")).lower() == "true"
        pt_size = int(float(row.get("pt_size", 68)))
        p_font = get_font(pt_font_name, pt_size, bold=pt_bold)
        p_bbox = DUMMY_DRAW.textbbox((0, 0), pt, font=p_font) if pt else (0, 0, 70, 50)
        p_w = p_bbox[2] - p_bbox[0]
        p_h = p_bbox[3] - p_bbox[1]
        pt_right = 705
        pt_bottom = 995
        pt_width = max(90, p_w + 28)
        pt_height = max(75, p_h + 28)
        pt_left = pt_right - pt_width
        pt_top = pt_bottom - pt_height

    # 5. Rules Box (Auto-sizing for overflow prevention and card-type width awareness)
    r_font_name = row.get("rules_font", "Arial")
    r_bold = str(row.get("rules_bold", "True")).lower() == "true"
    rules_size = int(float(row.get("rules_size", 28)))
    rules_left = 45
    rules_bottom = 995
    rules_right = (pt_left - 15) if has_pt else 705

    if oracle_text:
        if len(oracle_text) < 70:
            rules_size = max(rules_size, 36)
        usable_w = (rules_right - rules_left) - 20
        while rules_size > 18:
            r_font = get_font(r_font_name, rules_size, bold=r_bold)
            lines = wrap_text(oracle_text, r_font, usable_w, DUMMY_DRAW)
            line_height = int(rules_size * 1.35)
            text_h = len(lines) * line_height
            if text_h <= 430:
                break
            rules_size -= 2
        box_h = max(80, text_h + 36)
        rules_top = max(520, rules_bottom - box_h)
    else:
        rules_top = 760

    return {
        "name": (name_left, name_top, name_right, name_bottom, name_size),
        "cost": (cost_left, cost_top, cost_right, cost_bottom, c_size),
        "type": (type_left, type_top, type_right, type_bottom, type_size),
        "rules": (rules_left, rules_top, rules_right, rules_bottom, rules_size),
        "pt": (pt_left, pt_top, pt_right, pt_bottom, int(float(row.get("pt_size", 68)))),
    }


# ================= Central Card Rendering =================
# ================= Reusable Text Box Control Widget =================
class TextBoxSettingsWidget(QWidget):
    def __init__(self, def_size: int, def_l: int, def_t: int, def_r: int, def_b: int, change_cb, max_size: int = 180):
        super().__init__()
        self.change_cb = change_cb
        layout = QFormLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        self.combo_font = QComboBox()
        self.combo_font.addItems(["Arial", "Times New Roman"])
        self.combo_font.currentIndexChanged.connect(self.change_cb)
        layout.addRow("Font (Hotkeys 1/2):", self.combo_font)

        self.chk_bold = QCheckBox("Bold")
        self.chk_bold.setChecked(True)
        self.chk_bold.stateChanged.connect(self.change_cb)
        layout.addRow("", self.chk_bold)

        self.slider_size = self._make_slider(10, max_size, def_size)
        layout.addRow("Font Size (Scroll):", self.slider_size)

        self.slider_right = self._make_slider(50, 745, def_r)
        layout.addRow("Right X:", self.slider_right)

        self.slider_top = self._make_slider(5, 1030, def_t)
        layout.addRow("Top Y:", self.slider_top)

        self.slider_left = self._make_slider(5, 700, def_l)
        layout.addRow("Left X:", self.slider_left)

        self.slider_bottom = self._make_slider(20, 1045, def_b)
        layout.addRow("Bottom Y:", self.slider_bottom)

    def _make_slider(self, min_v, max_v, def_v):
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(min_v, max_v)
        s.setValue(def_v)
        s.valueChanged.connect(self.change_cb)
        return s

    def get_settings(self) -> dict:
        return {
            "font": self.combo_font.currentText(),
            "bold": self.chk_bold.isChecked(),
            "size": self.slider_size.value(),
            "left": self.slider_left.value(),
            "top": self.slider_top.value(),
            "right": self.slider_right.value(),
            "bottom": self.slider_bottom.value(),
        }

    def set_settings(self, font_name: str, bold: bool, size: int, left: int, top: int, right: int, bottom: int):
        self.combo_font.blockSignals(True)
        self.combo_font.setCurrentText(font_name)
        self.combo_font.blockSignals(False)

        self.chk_bold.blockSignals(True)
        self.chk_bold.setChecked(bold)
        self.chk_bold.blockSignals(False)

        for slider, val in [
            (self.slider_size, size),
            (self.slider_left, left),
            (self.slider_top, top),
            (self.slider_right, right),
            (self.slider_bottom, bottom),
        ]:
            slider.blockSignals(True)
            slider.setValue(val)
            slider.blockSignals(False)


# ================= Interactive Card WYSIWYG Canvas =================
class CardCanvas(QWidget):
    def __init__(self, parent_app):
        super().__init__()
        self.app = parent_app
        self.pixmap = None
        self.selected_elem = "name"
        self.drag_mode = None
        self.active_handle = None
        self.drag_start_screen = None
        self.drag_start_coords = None
        self.has_pt = True

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(460, 644)

    def set_pixmap(self, pixmap: QPixmap):
        self.pixmap = pixmap
        self.update()

    def get_scale_and_offsets(self):
        w, h = self.width(), self.height()
        if w == 0 or h == 0:
            return 1.0, 0, 0
        scale = min(w / float(CARD_WIDTH), h / float(CARD_HEIGHT))
        off_x = (w - (CARD_WIDTH * scale)) / 2.0
        off_y = (h - (CARD_HEIGHT * scale)) / 2.0
        return scale, off_x, off_y

    def card_to_widget(self, cx: float, cy: float) -> tuple[float, float]:
        scale, off_x, off_y = self.get_scale_and_offsets()
        return (cx * scale) + off_x, (cy * scale) + off_y

    def widget_to_card(self, wx: float, wy: float) -> tuple[float, float]:
        scale, off_x, off_y = self.get_scale_and_offsets()
        return (wx - off_x) / scale, (wy - off_y) / scale

    def get_element_rect(self, elem: str) -> tuple[int, int, int, int] | None:
        if elem == "art":
            x_off = self.app.slider_x.value()
            y_off = self.app.slider_y.value()
            scale = self.app.slider_scale.value() / 100.0
            base_w = int(640 * scale)
            base_h = int(500 * scale)
            cx = (CARD_WIDTH - base_w) // 2 + x_off
            cy = (CARD_HEIGHT - base_h) // 2 + y_off
            return cx, cy, cx + base_w, cy + base_h

        w_map = {
            "name": self.app.editor_name,
            "cost": self.app.editor_cost,
            "type": self.app.editor_type,
            "rules": self.app.editor_rules,
            "pt": self.app.editor_pt,
        }
        widget = w_map.get(elem)
        if not widget or (elem == "pt" and not self.has_pt):
            return None
        cfg = widget.get_settings()
        return cfg["left"], cfg["top"], cfg["right"], cfg["bottom"]

    def hit_test_handle(self, wx: float, wy: float, rect: tuple[int, int, int, int]) -> str | None:
        l, t, r, b = rect
        corners = {
            "tl": (l, t),
            "tr": (r, t),
            "bl": (l, b),
            "br": (r, b),
        }
        for handle, (cx, cy) in corners.items():
            sx, sy = self.card_to_widget(cx, cy)
            if abs(wx - sx) <= 8 and abs(wy - sy) <= 8:
                return handle
        return None

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        wx, wy = pos.x(), pos.y()
        self.drag_start_screen = pos

        # Check handles on current selection first
        cur_rect = self.get_element_rect(self.selected_elem)
        if cur_rect and self.selected_elem != "art":
            handle = self.hit_test_handle(wx, wy, cur_rect)
            if handle:
                self.drag_mode = "resize"
                self.active_handle = handle
                self.drag_start_coords = cur_rect
                return

        # Check all text boxes
        order = ["pt", "cost", "name", "type", "rules"] if self.has_pt else ["cost", "name", "type", "rules"]
        for elem in order:
            rect = self.get_element_rect(elem)
            if not rect:
                continue
            l, t, r, b = rect
            sx1, sy1 = self.card_to_widget(l, t)
            sx2, sy2 = self.card_to_widget(r, b)
            if min(sx1, sx2) <= wx <= max(sx1, sx2) and min(sy1, sy2) <= wy <= max(sy1, sy2):
                self.selected_elem = elem
                self.app.sync_tab_from_canvas(elem)
                self.drag_mode = "move"
                self.drag_start_coords = rect
                self.update()
                return

        # Check art
        art_rect = self.get_element_rect("art")
        if art_rect:
            al, at, ar, ab = art_rect
            asx1, asy1 = self.card_to_widget(al, at)
            asx2, asy2 = self.card_to_widget(ar, ab)
            if asx1 <= wx <= asx2 and asy1 <= wy <= asy2:
                self.selected_elem = "art"
                self.app.sync_tab_from_canvas("art")
                self.drag_mode = "move_art"
                self.drag_start_coords = (self.app.slider_x.value(), self.app.slider_y.value())
                self.update()

    def mouseMoveEvent(self, event):
        pos = event.position()
        wx, wy = pos.x(), pos.y()

        if not self.drag_mode:
            # Update cursors on hover
            cur_rect = self.get_element_rect(self.selected_elem)
            if cur_rect and self.selected_elem != "art":
                handle = self.hit_test_handle(wx, wy, cur_rect)
                if handle in ("tl", "br"):
                    self.setCursor(Qt.CursorShape.SizeFDiagCursor)
                    return
                elif handle in ("tr", "bl"):
                    self.setCursor(Qt.CursorShape.SizeBDiagCursor)
                    return
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return

        scale, _, _ = self.get_scale_and_offsets()
        dx = (wx - self.drag_start_screen.x()) / scale
        dy = (wy - self.drag_start_screen.y()) / scale

        if self.drag_mode == "move":
            l, t, r, b = self.drag_start_coords
            w = r - l
            h = b - t
            nl = max(5, min(745 - w, int(l + dx)))
            nt = max(5, min(1045 - h, int(t + dy)))
            self.app.set_element_coords(self.selected_elem, nl, nt, nl + w, nt + h)

        elif self.drag_mode == "resize":
            l, t, r, b = self.drag_start_coords
            if self.active_handle == "tl":
                nl = min(r - 20, max(5, int(l + dx)))
                nt = min(b - 20, max(5, int(t + dy)))
                self.app.set_element_coords(self.selected_elem, nl, nt, r, b)
            elif self.active_handle == "tr":
                nr = max(l + 20, min(745, int(r + dx)))
                nt = min(b - 20, max(5, int(t + dy)))
                self.app.set_element_coords(self.selected_elem, l, nt, nr, b)
            elif self.active_handle == "bl":
                nl = min(r - 20, max(5, int(l + dx)))
                nb = max(t + 20, min(1045, int(b + dy)))
                self.app.set_element_coords(self.selected_elem, nl, t, r, nb)
            elif self.active_handle == "br":
                nr = max(l + 20, min(745, int(r + dx)))
                nb = max(t + 20, min(1045, int(b + dy)))
                self.app.set_element_coords(self.selected_elem, l, t, nr, nb)

        elif self.drag_mode == "move_art":
            ox, oy = self.drag_start_coords
            self.app.slider_x.setValue(int(ox + dx))
            self.app.slider_y.setValue(int(oy + dy))

        self.update()

    def mouseReleaseEvent(self, event):
        self.drag_mode = None
        self.active_handle = None
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        step = 1 if delta > 0 else -1

        if self.selected_elem == "art":
            cur = self.app.slider_scale.value()
            self.app.slider_scale.setValue(max(20, min(300, cur + (step * 5))))
        else:
            w_map = {
                "name": self.app.editor_name,
                "cost": self.app.editor_cost,
                "type": self.app.editor_type,
                "rules": self.app.editor_rules,
                "pt": self.app.editor_pt,
            }
            widget = w_map.get(self.selected_elem)
            if widget:
                cur = widget.slider_size.value()
                widget.slider_size.setValue(max(10, min(180, cur + (step * 2))))

        self.update()
        event.accept()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(30, 30, 30))

        if not self.pixmap:
            painter.setPen(QColor(180, 180, 180))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No Preview")
            return

        scale, off_x, off_y = self.get_scale_and_offsets()
        target_rect = QRectF(off_x, off_y, CARD_WIDTH * scale, CARD_HEIGHT * scale)
        painter.drawPixmap(
            target_rect.toRect(),
            self.pixmap.scaled(
                target_rect.size().toSize(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ),
        )

        elements = ["name", "cost", "type", "rules"]
        if self.has_pt:
            elements.append("pt")
        if self.selected_elem == "art":
            elements.append("art")

        for elem in elements:
            rect = self.get_element_rect(elem)
            if not rect:
                continue
            l, t, r, b = rect
            sx1, sy1 = self.card_to_widget(l, t)
            sx2, sy2 = self.card_to_widget(r, b)
            box_rect = QRectF(sx1, sy1, sx2 - sx1, sy2 - sy1)

            if elem == self.selected_elem:
                painter.setPen(QPen(QColor(0, 220, 255), 2, Qt.PenStyle.SolidLine))
                painter.drawRect(box_rect)

                # Draw corner resize handles
                painter.setPen(QPen(QColor(0, 0, 0), 1))
                painter.setBrush(QColor(255, 255, 255))
                for hx, hy in [(sx1, sy1), (sx2, sy1), (sx1, sy2), (sx2, sy2)]:
                    painter.drawRect(QRectF(hx - 4, hy - 4, 8, 8))

                # Label tag
                tag_text = elem.upper()
                painter.fillRect(QRectF(sx1, max(0, sy1 - 18), 44, 16), QColor(0, 220, 255, 200))
                painter.setPen(QColor(0, 0, 0))
                font = QFont("Arial", 8, QFont.Weight.Bold)
                painter.setFont(font)
                painter.drawText(QRectF(sx1, max(0, sy1 - 18), 44, 16), Qt.AlignmentFlag.AlignCenter, tag_text)
            else:
                painter.setPen(QPen(QColor(120, 160, 255, 90), 1, Qt.PenStyle.DashLine))
                painter.drawRect(box_rect)


# ================= Crop Canvas =================
class CropCanvas(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.pil_image = None
        self.qpixmap = None
        self.mode = "rect"
        self.rect_start = None
        self.rect_current = None
        self.drag_start_pos = None
        self.is_dragging = False
        self.poly_points = []
        self.current_mouse_pos = None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(500, 500)

    def load_image(self, pil_img: Image.Image):
        self.pil_image = pil_img.convert("RGB")
        self.rect_start = None
        self.rect_current = None
        self.drag_start_pos = None
        self.is_dragging = False
        self.poly_points = []
        self.current_mouse_pos = None

        w, h = self.pil_image.size
        data = self.pil_image.tobytes("raw", "RGB")
        qimg = QImage(data, w, h, 3 * w, QImage.Format.Format_RGB888)
        self.qpixmap = QPixmap.fromImage(qimg)
        self.update()

    def get_scale_and_offsets(self):
        if not self.pil_image or self.width() == 0 or self.height() == 0:
            return 1.0, 0, 0
        img_w, img_h = self.pil_image.size
        scale = min(self.width() / img_w, self.height() / img_h)
        off_x = (self.width() - (img_w * scale)) / 2
        off_y = (self.height() - (img_h * scale)) / 2
        return scale, off_x, off_y

    def widget_to_img_coords(self, pt: QPointF):
        scale, off_x, off_y = self.get_scale_and_offsets()
        x = (pt.x() - off_x) / scale
        y = (pt.y() - off_y) / scale
        img_w, img_h = self.pil_image.size
        return max(0, min(img_w, x)), max(0, min(img_h, y))

    def mousePressEvent(self, event):
        if not self.pil_image:
            return
        pos = event.position()
        if event.button() == Qt.MouseButton.LeftButton:
            if self.mode == "rect":
                self.drag_start_pos = pos
            elif self.mode == "poly":
                img_x, img_y = self.widget_to_img_coords(pos)
                self.poly_points.append((img_x, img_y))
                self.update()

    def mouseMoveEvent(self, event):
        if not self.pil_image:
            return
        self.current_mouse_pos = event.position()
        if self.mode == "rect" and self.drag_start_pos:
            if not self.is_dragging:
                delta = (self.current_mouse_pos - self.drag_start_pos).manhattanLength()
                if delta > 4:
                    self.is_dragging = True
                    self.rect_start = self.drag_start_pos
            if self.is_dragging:
                self.rect_current = self.current_mouse_pos
                self.update()
        elif self.mode == "poly" and self.poly_points:
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_start_pos = None
            self.is_dragging = False

    def mouseDoubleClickEvent(self, event):
        self.window().finish_crop()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(40, 40, 40))

        if not self.qpixmap:
            painter.setPen(QColor(180, 180, 180))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No Image Loaded")
            return

        scale, off_x, off_y = self.get_scale_and_offsets()
        target_rect = QRectF(off_x, off_y, self.pil_image.width * scale, self.pil_image.height * scale)
        painter.drawPixmap(
            target_rect.toRect(),
            self.qpixmap.scaled(
                target_rect.size().toSize(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ),
        )

        if self.mode == "rect" and self.rect_start and self.rect_current:
            r = QRectF(self.rect_start, self.rect_current).normalized()
            painter.setPen(QPen(QColor(0, 220, 255), 2, Qt.PenStyle.DashLine))
            painter.drawRect(r)

        if self.mode == "poly" and self.poly_points:
            painter.setPen(QPen(QColor(255, 80, 80), 2))
            screen_pts = []
            for px, py in self.poly_points:
                sx = (px * scale) + off_x
                sy = (py * scale) + off_y
                screen_pts.append(QPointF(sx, sy))
                painter.fillRect(QRectF(sx - 4, sy - 4, 8, 8).toRect(), QColor(255, 255, 0))

            for i in range(len(screen_pts) - 1):
                painter.drawLine(screen_pts[i], screen_pts[i + 1])

            if self.current_mouse_pos:
                painter.setPen(QPen(QColor(255, 180, 180), 1, Qt.PenStyle.DotLine))
                painter.drawLine(screen_pts[-1], self.current_mouse_pos)

    def get_cropped_image(self) -> tuple[Image.Image, dict]:
        if not self.pil_image:
            return None, {}
        img_w, img_h = self.pil_image.size

        if self.mode == "rect" and self.rect_start and self.rect_current:
            p1 = self.widget_to_img_coords(self.rect_start)
            p2 = self.widget_to_img_coords(self.rect_current)
            left = max(0, min(p1[0], p2[0]))
            top = max(0, min(p1[1], p2[1]))
            right = min(img_w, max(p1[0], p2[0]))
            bottom = min(img_h, max(p1[1], p2[1]))
            if (right - left) > 5 and (bottom - top) > 5:
                return self.pil_image.crop((left, top, right, bottom)), {"mode": "rect", "coords": [left, top, right, bottom]}

        elif self.mode == "poly" and len(self.poly_points) >= 3:
            mask = Image.new("L", (img_w, img_h), 0)
            draw = ImageDraw.Draw(mask)
            draw.polygon(self.poly_points, fill=255)
            white_bg = Image.new("RGB", (img_w, img_h), (255, 255, 255))
            masked = Image.composite(self.pil_image, white_bg, mask)
            bbox = mask.getbbox()
            return (masked.crop(bbox) if bbox else masked), {"mode": "poly", "coords": self.poly_points}

        return self.pil_image.copy(), {"mode": "none"}


class SearchLineEdit(QLineEdit):
    def focusInEvent(self, event):
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clearFocus()
            return
        super().keyPressEvent(event)


# ================= Main Studio Application =================
def qimage_to_pil(qimg: QImage) -> Image.Image:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    qimg.save(buf, "PNG")
    return Image.open(io.BytesIO(bytes(buf.data())))


def image_from_mime(mime) -> Image.Image | None:
    """Reads an image from clipboard/drag data: image data, a local file, or an image URL."""
    if mime.hasImage():
        qimg = mime.imageData()
        if isinstance(qimg, QImage) and not qimg.isNull():
            return qimage_to_pil(qimg)
    if mime.hasUrls():
        for url in mime.urls():
            try:
                if url.isLocalFile():
                    return Image.open(url.toLocalFile())
                if url.scheme() in ("http", "https"):
                    resp = requests.get(url.toString(), headers={"User-Agent": "CardStudio/1.0"}, timeout=30)
                    resp.raise_for_status()
                    return Image.open(io.BytesIO(resp.content))
            except (OSError, requests.RequestException):
                continue
    return None


class _JobSignals(QObject):
    done = pyqtSignal(object, object)  # (result, error)


class BackgroundJob(QRunnable):
    """Runs fn(*args) on a worker thread and reports (result, error) back on the main thread.
    Jobs whose skip_if() is true by the time they start finish at once without running."""

    def __init__(self, fn, *args, skip_if=None):
        super().__init__()
        self.setAutoDelete(False)  # kept alive by _running_jobs until its reply is delivered
        self.fn = fn
        self.args = args
        self.skip_if = skip_if
        self.signals = _JobSignals()

    def run(self):
        result, error = None, None
        if not (self.skip_if and self.skip_if()):
            try:
                result = self.fn(*self.args)
            except Exception as e:  # handed to the UI rather than lost on the worker thread
                error = e
        try:
            self.signals.done.emit(result, error)
        except RuntimeError:
            pass  # the app is shutting down


_art_pool = None
_running_jobs = set()


def art_pool() -> QThreadPool:
    """Shared pool for search and download jobs; outlives any one dialog so closing never blocks."""
    global _art_pool
    if _art_pool is None:
        _art_pool = QThreadPool()
        _art_pool.setMaxThreadCount(6)
    return _art_pool


def start_job(callback, fn, *args, skip_if=None):
    """Runs fn(*args) in the background, then callback(result, error) on the main thread."""
    job = BackgroundJob(fn, *args, skip_if=skip_if)
    _running_jobs.add(job)

    def finished(result, error):
        _running_jobs.discard(job)
        callback(result, error)

    job.signals.done.connect(finished)
    art_pool().start(job)


def wait_for_background_jobs():
    if _art_pool is not None:
        _art_pool.waitForDone(3000)


class ArtSearchDialog(QDialog):
    """Searches open-access public domain collections and returns the chosen image."""

    THUMB = 180
    SHORT_SOURCE = {
        "Openverse": "Openverse",
        "Cleveland Museum of Art": "Cleveland Museum",
        "Art Institute of Chicago": "Art Inst. Chicago",
    }

    def __init__(self, query: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Find Public Domain Art")
        self.resize(1120, 780)
        self.chosen_image = None
        self.chosen_credit = ""
        self.generation = 0  # bumped on every new search so late replies are dropped
        self.page = 1
        self.query = ""
        self.active_sources = []
        self.pending = 0
        self.found_this_page = 0
        self.errors = []
        self.page_results = {}  # source -> results, held until every source has replied

        placeholder = QPixmap(self.THUMB, self.THUMB)
        placeholder.fill(QColor("#d8d8d8"))
        self.placeholder_icon = QIcon(placeholder)

        layout = QVBoxLayout(self)

        search_row = QHBoxLayout()
        self.query_input = QLineEdit(query)
        self.query_input.setPlaceholderText(
            "Search terms, e.g. dragon, knight, owl. Add 'engraving' or 'woodcut' for prints rather than photos"
        )
        self.query_input.returnPressed.connect(self.new_search)
        search_row.addWidget(self.query_input, stretch=1)
        btn_search = QPushButton("🔎 Search")
        btn_search.setAutoDefault(False)
        btn_search.clicked.connect(self.new_search)
        search_row.addWidget(btn_search)
        layout.addLayout(search_row)

        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("Sources:"))
        self.source_checks = {}
        for name in art_search.SOURCES:
            chk = QCheckBox(name)
            chk.setChecked(True)
            self.source_checks[name] = chk
            source_row.addWidget(chk)
        source_row.addStretch()
        source_row.addWidget(QLabel("<i>All results are public domain or CC0.</i>"))
        layout.addLayout(source_row)

        self.results_list = QListWidget()
        self.results_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.results_list.setIconSize(QSize(self.THUMB, self.THUMB))
        self.results_list.setGridSize(QSize(self.THUMB + 28, self.THUMB + 64))
        self.results_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.results_list.setMovement(QListWidget.Movement.Static)
        self.results_list.setWordWrap(True)
        self.results_list.setUniformItemSizes(True)
        self.results_list.currentItemChanged.connect(self.on_selection_changed)
        self.results_list.itemDoubleClicked.connect(lambda _item: self.use_selected())
        layout.addWidget(self.results_list, stretch=1)

        self.lbl_credit = QLabel("Double-click an image, or select it and press Use This Image.")
        self.lbl_credit.setWordWrap(True)
        self.lbl_credit.setStyleSheet("color: #888;")
        self.lbl_credit.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_credit)

        bottom = QHBoxLayout()
        self.lbl_status = QLabel("")
        bottom.addWidget(self.lbl_status, stretch=1)
        self.btn_more = QPushButton("More Results")
        self.btn_more.clicked.connect(self.load_more)
        self.btn_page = QPushButton("🌐 Open Source Page")
        self.btn_page.clicked.connect(self.open_source_page)
        self.btn_use = QPushButton("Use This Image")
        self.btn_use.setStyleSheet("background: #0d6efd; color: white; font-weight: bold; padding: 6px 14px;")
        self.btn_use.clicked.connect(self.use_selected)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        for btn in (self.btn_more, self.btn_page, self.btn_use, btn_cancel):
            btn.setAutoDefault(False)  # Enter in the search box searches, it never picks an image
            bottom.addWidget(btn)
        for btn in (self.btn_more, self.btn_page, self.btn_use):
            btn.setEnabled(False)
        layout.addLayout(bottom)

        if query.strip():
            QTimer.singleShot(0, self.new_search)

    # Background work
    def run_job(self, callback, fn, *args):
        """Starts a job tied to the current search: a new search or closing the dialog cancels it."""
        generation = self.generation

        def is_stale():
            return generation != self.generation

        def finished(result, error):
            if not is_stale():
                callback(result, error)

        start_job(finished, fn, *args, skip_if=is_stale)

    def done(self, result):
        self.generation += 1  # cancel anything still queued or downloading
        super().done(result)

    # Searching
    def new_search(self):
        query = self.query_input.text().strip()
        sources = [name for name, chk in self.source_checks.items() if chk.isChecked()]
        if not query:
            self.lbl_status.setText("Type something to search for.")
            return
        if not sources:
            self.lbl_status.setText("Tick at least one source.")
            return
        self.generation += 1
        self.results_list.clear()
        self.query = query
        self.active_sources = sources
        self.page = 1
        self.fetch_page()

    def load_more(self):
        self.page += 1
        self.fetch_page()

    def fetch_page(self):
        self.pending = len(self.active_sources)
        self.found_this_page = 0
        self.errors = []
        self.page_results = {}
        self.btn_more.setEnabled(False)
        self.lbl_status.setText(f"Searching for '{self.query}'…")
        for source in self.active_sources:
            self.run_job(
                lambda results, error, source=source: self.on_results(source, results, error),
                art_search.search, source, self.query, self.page,
            )

    def on_results(self, source, results, error):
        self.pending -= 1
        if error is not None:
            self.errors.append(str(error))
        self.page_results[source] = results or []
        self.found_this_page += len(results or [])

        if self.pending == 0:
            # Interleave the sources so photos from one don't bury prints from another
            queues = [self.page_results.get(src, []) for src in self.active_sources]
            for i in range(max((len(q) for q in queues), default=0)):
                for q in queues:
                    if i < len(q):
                        self.add_result(q[i])
            total = self.results_list.count()
            msg = f"{total} images found." if total else f"Nothing found for '{self.query}'. Try broader words."
            if self.errors:
                msg += "  ⚠ " + "  ".join(self.errors)
            self.lbl_status.setText(msg)
            self.btn_more.setEnabled(self.found_this_page > 0)

    def add_result(self, result):
        title = result.title or "Untitled"
        if len(title) > 30:
            title = title[:29].rstrip() + "…"
        item = QListWidgetItem(self.placeholder_icon, f"{title}\n{self.SHORT_SOURCE.get(result.source, result.source)}")
        item.setData(Qt.ItemDataRole.UserRole, result)
        item.setToolTip(result.credit)
        self.results_list.addItem(item)
        self.run_job(lambda data, err: self.on_thumbnail(item, data, err), art_search.download, result.thumb_url)

    def on_thumbnail(self, item: QListWidgetItem, data, error):
        pix = QPixmap()
        if error is not None or not data or not pix.loadFromData(data):
            item.setText(item.text().split("\n")[0] + "\n(no preview)")
            return
        pix = pix.scaled(
            self.THUMB, self.THUMB, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        # Centre on a square canvas so every tile, and its caption, lines up
        square = QPixmap(self.THUMB, self.THUMB)
        square.fill(Qt.GlobalColor.transparent)
        painter = QPainter(square)
        painter.drawPixmap((self.THUMB - pix.width()) // 2, (self.THUMB - pix.height()) // 2, pix)
        painter.end()
        item.setIcon(QIcon(square))

    # Choosing
    def selected_result(self):
        item = self.results_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def on_selection_changed(self, current, _previous):
        result = current.data(Qt.ItemDataRole.UserRole) if current else None
        self.btn_use.setEnabled(result is not None)
        self.btn_page.setEnabled(bool(result and result.page_url))
        if result:
            self.lbl_credit.setText(result.credit)

    def open_source_page(self):
        result = self.selected_result()
        if result and result.page_url:
            QDesktopServices.openUrl(QUrl(result.page_url))

    def use_selected(self):
        result = self.selected_result()
        if result is None:
            return
        self.btn_use.setEnabled(False)
        self.results_list.setEnabled(False)
        self.lbl_status.setText("Downloading the full-size image…")
        self.run_job(lambda data, err: self.on_full_image(result, data, err), art_search.download, result.full_url)

    def on_full_image(self, result, data, error):
        image = None
        if error is None:
            try:
                image = Image.open(io.BytesIO(data))
                image.load()
            except OSError as e:
                error = e
        if image is None:
            self.lbl_status.setText(f"Couldn't download that image ({error}). Try another.")
            self.results_list.setEnabled(True)
            self.btn_use.setEnabled(True)
            return
        self.chosen_image = image
        self.chosen_credit = result.credit
        self.accept()


class ImportListDialog(QDialog):
    """Paste a decklist and/or CubeCobra links to create a new card list."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Import Card List")
        self.resize(560, 620)
        self.result_info = None

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. mono_red")
        form.addRow("List name:", self.name_input)
        layout.addLayout(form)

        intro = QLabel(
            "Paste a decklist (Arena, MTGO, Moxfield, or one card per line) and/or CubeCobra links.<br>"
            "Cards you've already finished in another list keep their layout."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.text_input = QPlainTextEdit()
        self.text_input.setPlaceholderText(
            "4 Lightning Bolt\n4 Ragavan, Nimble Pilferer\n20 Mountain\n\nSideboard\n2 Pyroblast\n\n"
            "https://cubecobra.com/cube/overview/..."
        )
        layout.addWidget(self.text_input, stretch=1)

        self.log_label = QLabel("")
        self.log_label.setWordWrap(True)
        self.log_label.setStyleSheet("color: #888;")
        layout.addWidget(self.log_label)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Import")
        self.buttons.accepted.connect(self.run_import)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def log(self, msg: str):
        self.log_label.setText(msg)
        QApplication.processEvents()

    def run_import(self):
        name = clean_list_name(self.name_input.text())
        if not name:
            QMessageBox.warning(self, "Import", "Give the list a name.")
            return
        if name in available_lists():
            answer = QMessageBox.question(
                self, "Replace list?",
                f"A list named '{name}' already exists. Replace its cards with this list?\n"
                "Cards you've already finished keep their layout.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        self.buttons.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.result_info = import_list(self.text_input.toPlainText(), name, log=self.log)
        except (ValueError, requests.RequestException) as e:
            QMessageBox.warning(self, "Import failed", str(e))
            return
        finally:
            QApplication.restoreOverrideCursor()
            self.buttons.setEnabled(True)

        info = self.result_info
        msg = f"Imported {info['rows']} cards into '{info['list_name']}' ({info['reused']} already laid out)."
        if info["not_found"]:
            msg += "\n\nNot found on Scryfall (check the spelling):\n" + "\n".join(info["not_found"])
        QMessageBox.information(self, "Import complete", msg)
        self.accept()


class CardEditorApp(QMainWindow):
    def __init__(self, list_name: str = DEFAULT_LIST):
        super().__init__()
        self.resize(1420, 940)
        self.setAcceptDrops(True)
        self.settings = QSettings("zeta-cube", "card-studio")
        self.style = load_style()
        self.list_name = list_name
        self.settings.setValue("last_list", list_name)
        self.input_csv, self.output_csv = list_paths(list_name)
        self.setWindowTitle(f"MTG Playtest Card Studio — {list_name}")

        os.makedirs(IMAGES_DIR, exist_ok=True)
        os.makedirs(CROPPED_DIR, exist_ok=True)
        os.makedirs(PLAYTEST_CARDS_DIR, exist_ok=True)

        self.df = self.load_dataset()
        self.current_idx = 0
        self.raw_source_image = None
        self.cropped_art_image = None
        self.crop_metadata = {}

        self.render_timer = QTimer()
        self.render_timer.setSingleShot(True)
        self.render_timer.setInterval(30)
        self.render_timer.timeout.connect(self.update_live_preview)

        self.setup_ui()
        QApplication.instance().installEventFilter(self)
        resume_idx = self.find_first_pending_idx()
        self.load_card(resume_idx)

    def find_first_pending_idx(self) -> int:
        for i in range(len(self.df)):
            if str(self.df.iloc[i].get("processed_status", "")).strip().lower() != "done":
                return i
        return 0

    def load_dataset(self) -> pd.DataFrame:
        csv_file = self.output_csv if os.path.exists(self.output_csv) else self.input_csv
        if not os.path.exists(csv_file):
            QMessageBox.critical(self, "Error", f"Could not find '{self.input_csv}'.")
            sys.exit(1)

        df = pd.read_csv(csv_file, dtype=str).fillna("")
        df["Typeline"] = df["Typeline"].apply(reorder_summon_typeline)

        if "processed_status" not in df.columns:
            df["processed_status"] = "Pending"

        is_done = df["processed_status"].str.strip().str.lower() == "done"
        num_pending = (~is_done).sum()

        box_size_defaults = {
            "name": "78",
            "cost": "78",
            "type": "42",
            "rules": "28",
            "pt": "68",
        }

        for prefix, def_sz in box_size_defaults.items():
            font_col = f"{prefix}_font"
            if font_col not in df.columns:
                df[font_col] = [random.choice(["Arial", "Times New Roman"]) for _ in range(len(df))]
            else:
                df[font_col] = df[font_col].apply(
                    lambda x: x if x in ("Arial", "Times New Roman") else random.choice(["Arial", "Times New Roman"])
                )

            # Keep randomized bolding for pending cards
            bold_col = f"{prefix}_bold"
            if bold_col not in df.columns:
                df[bold_col] = "True"
            if num_pending > 0:
                df.loc[~is_done, bold_col] = [str(random.choice([True, False])) for _ in range(num_pending)]

            size_col = f"{prefix}_size"
            if size_col not in df.columns:
                df[size_col] = def_sz
            else:
                df.loc[~is_done, size_col] = def_sz

        # Learned baseline values for new cards
        meta_defaults = {
            "brightness": "1.0",
            "contrast": "2.2",
            "rotation": "0",
            "scale": "1.25",
            "x_offset": "0",
            "y_offset": "-60",
            "invert_art": "False",
            "crop_data": "",
            "cropped_image_path": "",
            "art_credit": "",
        }
        for col, val in meta_defaults.items():
            if col not in df.columns:
                df[col] = val
            elif val:
                # Cards imported alongside finished ones have these columns, but blank
                df.loc[df[col].str.strip() == "", col] = val

        return df

    def setup_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        root_layout = QVBoxLayout(main_widget)

        list_bar = QHBoxLayout()
        list_bar.addWidget(QLabel("<b>Card List:</b>"))
        self.combo_list = QComboBox()
        self.combo_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.combo_list.setMinimumWidth(220)
        self.refresh_list_combo()
        self.combo_list.currentTextChanged.connect(self.on_list_selected)
        list_bar.addWidget(self.combo_list)
        btn_import = QPushButton("📋 Import Decklist / CubeCobra…")
        btn_import.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_import.clicked.connect(self.open_import_dialog)
        list_bar.addWidget(btn_import)
        list_bar.addStretch()

        list_bar.addWidget(QLabel("<b>Card Style:</b>"))
        self.btn_paper = QPushButton("Paper")
        self.btn_paper.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_paper.setToolTip("Background colour of every card")
        self.btn_paper.clicked.connect(lambda: self.pick_style_colour("paper"))
        list_bar.addWidget(self.btn_paper)
        self.btn_ink = QPushButton("Ink")
        self.btn_ink.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_ink.setToolTip("Colour of the text and art")
        self.btn_ink.clicked.connect(lambda: self.pick_style_colour("ink"))
        list_bar.addWidget(self.btn_ink)

        self.chk_grain = QCheckBox("Grain")
        self.chk_grain.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chk_grain.setToolTip("Toner specks and scanner fibres scattered across the card")
        self.chk_grain.setChecked(bool(self.style["grain"]))
        self.chk_grain.toggled.connect(self.on_style_changed)
        list_bar.addWidget(self.chk_grain)
        self.chk_toner_noise = QCheckBox("Toner Noise")
        self.chk_toner_noise.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chk_toner_noise.setToolTip("Rough ink edges and white pinholes in the text and art")
        self.chk_toner_noise.setChecked(bool(self.style["toner_noise"]))
        self.chk_toner_noise.toggled.connect(self.on_style_changed)
        list_bar.addWidget(self.chk_toner_noise)
        self.update_style_swatches()

        root_layout.addLayout(list_bar)

        top_bar = QHBoxLayout()
        self.lbl_status = QLabel("Card 1 / 1")
        self.lbl_status.setStyleSheet("font-size: 15px; font-weight: bold;")
        top_bar.addWidget(self.lbl_status)

        top_bar.addSpacing(15)
        btn_prev = QPushButton("◀ Previous")
        btn_prev.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_prev.clicked.connect(self.prev_card)
        top_bar.addWidget(btn_prev)

        self.spin_jump = QSpinBox()
        self.spin_jump.setMinimum(1)
        self.spin_jump.setMaximum(max(1, len(self.df)))
        self.spin_jump.valueChanged.connect(
            lambda val: self.load_card(val - 1) if (val - 1) != self.current_idx else None
        )
        top_bar.addWidget(QLabel("Jump to:"))
        top_bar.addWidget(self.spin_jump)

        btn_skip = QPushButton("Skip ▶")
        btn_skip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_skip.clicked.connect(self.next_card)
        top_bar.addWidget(btn_skip)

        top_bar.addSpacing(15)
        self.chk_skip_done = QCheckBox("Skip Completed Cards")
        self.chk_skip_done.setChecked(True)
        self.chk_skip_done.setStyleSheet("font-weight: bold; color: #0d6efd;")
        top_bar.addWidget(self.chk_skip_done)

        top_bar.addSpacing(15)
        top_bar.addWidget(QLabel("Search Card:"))
        self.search_card_input = SearchLineEdit()
        self.search_card_input.setPlaceholderText("Type card name... (Ctrl+F)")
        self.search_card_input.setClearButtonEnabled(True)
        self.search_card_input.setFixedWidth(220)
        self.search_card_input.setStyleSheet("padding: 3px 6px; font-size: 13px;")

        card_names = [str(n).strip() for n in self.df["Name of the card"] if str(n).strip()]
        self.card_completer = QCompleter(card_names, self)
        self.card_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.card_completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.card_completer.setMaxVisibleItems(15)
        self.search_card_input.setCompleter(self.card_completer)

        self.search_card_input.returnPressed.connect(lambda: self.go_to_card_by_name())
        self.card_completer.activated.connect(self.go_to_card_by_name)

        btn_find = QPushButton("Go")
        btn_find.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_find.clicked.connect(lambda: self.go_to_card_by_name())

        top_bar.addWidget(self.search_card_input)
        top_bar.addWidget(btn_find)

        self.search_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self.search_shortcut.activated.connect(self.focus_search_input)

        self.paste_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Paste), self)
        self.paste_shortcut.activated.connect(self.paste_image)

        top_bar.addStretch()
        root_layout.addLayout(top_bar)

        self.stack = QStackedWidget()
        root_layout.addWidget(self.stack)

        # Page 0: Missing Image
        self.page_missing = QWidget()
        m_layout = QVBoxLayout(self.page_missing)
        self.lbl_missing_title = QLabel("No image found")
        self.lbl_missing_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_missing_title.setStyleSheet("font-size: 18px; color: #888;")
        btn_browse = QPushButton("📁 Browse / Upload Image for this Card")
        btn_browse.setStyleSheet("font-size: 16px; padding: 12px;")
        btn_browse.clicked.connect(self.browse_image)

        art_search_row = QHBoxLayout()
        self.art_search_input = QLineEdit()
        self.art_search_input.setPlaceholderText("Search terms, e.g. dragon, knight, owl")
        self.art_search_input.setFixedWidth(320)
        self.art_search_input.returnPressed.connect(self.find_art)
        btn_find_art = QPushButton("🖼 Find Public Domain Art…")
        btn_find_art.setStyleSheet("font-weight: bold;")
        btn_find_art.clicked.connect(self.find_art)
        btn_search_art = QPushButton("🌐 pdimagearchive.org")
        btn_search_art.setToolTip("Search the Public Domain Image Archive in your browser")
        btn_search_art.clicked.connect(self.search_art)
        art_search_row.addStretch()
        art_search_row.addWidget(self.art_search_input)
        art_search_row.addWidget(btn_find_art)
        art_search_row.addWidget(btn_search_art)
        art_search_row.addStretch()

        paste_hint = QLabel(
            "Found one? Copy the image in your browser (right-click → Copy Image) and press ⌘V here,<br>"
            "or drag an image or image file onto this window."
        )
        paste_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        paste_hint.setStyleSheet("color: #888;")

        m_layout.addStretch()
        m_layout.addWidget(self.lbl_missing_title)
        m_layout.addWidget(btn_browse, alignment=Qt.AlignmentFlag.AlignCenter)
        m_layout.addSpacing(20)
        m_layout.addLayout(art_search_row)
        m_layout.addWidget(paste_hint)
        m_layout.addStretch()
        self.stack.addWidget(self.page_missing)

        # Page 1: Crop Tool
        self.page_crop = QWidget()
        crop_layout = QHBoxLayout(self.page_crop)
        self.crop_canvas = CropCanvas()
        crop_layout.addWidget(self.crop_canvas, stretch=4)

        crop_panel = QFrame()
        crop_panel.setFrameShape(QFrame.Shape.StyledPanel)
        c_p_layout = QVBoxLayout(crop_panel)

        c_p_layout.addWidget(
            QLabel("<b>Cropping</b><br>• Polygon: click vertices, double-click to finish.<br>• Rectangle: drag box, double-click or Enter to finish.")
        )

        self.btn_mode_rect = QPushButton("🔲 Rectangle Crop Mode")
        self.btn_mode_rect.setCheckable(True)
        self.btn_mode_rect.setChecked(True)
        self.btn_mode_rect.clicked.connect(lambda: self.set_crop_mode("rect"))
        c_p_layout.addWidget(self.btn_mode_rect)

        self.btn_mode_poly = QPushButton("📐 Polygon Crop Mode")
        self.btn_mode_poly.setCheckable(True)
        self.btn_mode_poly.clicked.connect(lambda: self.set_crop_mode("poly"))
        c_p_layout.addWidget(self.btn_mode_poly)

        btn_clear_crop = QPushButton("Clear Selection")
        btn_clear_crop.clicked.connect(self.reset_crop_canvas)
        c_p_layout.addWidget(btn_clear_crop)

        c_p_layout.addSpacing(20)
        btn_raw = QPushButton("✔ Accept As Is (No Crop)")
        btn_raw.clicked.connect(self.accept_no_crop)
        c_p_layout.addWidget(btn_raw)

        btn_crop_done = QPushButton("Crop & Proceed ➔")
        btn_crop_done.setStyleSheet("background: #0d6efd; color: white; font-weight: bold; padding: 10px;")
        btn_crop_done.clicked.connect(self.finish_crop)
        c_p_layout.addWidget(btn_crop_done)

        c_p_layout.addSpacing(20)
        btn_other_art = QPushButton("🖼 Find Different Art…")
        btn_other_art.clicked.connect(self.find_art)
        c_p_layout.addWidget(btn_other_art)
        btn_browse_other = QPushButton("📁 Browse for Image…")
        btn_browse_other.clicked.connect(self.browse_image)
        c_p_layout.addWidget(btn_browse_other)
        swap_hint = QLabel("Or paste (⌘V) / drag in a new image.")
        swap_hint.setStyleSheet("color: #888;")
        c_p_layout.addWidget(swap_hint)
        c_p_layout.addStretch()
        crop_layout.addWidget(crop_panel, stretch=1)
        self.stack.addWidget(self.page_crop)

        # Page 2: Card Construction (WYSIWYG Interactive)
        self.page_construct = QWidget()
        construct_layout = QHBoxLayout(self.page_construct)

        self.card_canvas = CardCanvas(self)
        construct_layout.addWidget(self.card_canvas, stretch=3)

        editor_panel = QFrame()
        editor_panel.setFrameShape(QFrame.Shape.StyledPanel)
        editor_layout = QVBoxLayout(editor_panel)

        self.tabs = QTabWidget()

        # Art Tab
        tab_art = QWidget()
        art_layout = QFormLayout(tab_art)
        self.slider_bright = self._make_slider(20, 250, 100)
        art_layout.addRow("Brightness:", self.slider_bright)
        self.slider_contrast = self._make_slider(50, 400, 220)
        art_layout.addRow("Contrast:", self.slider_contrast)
        self.slider_rot = self._make_slider(-180, 180, 0)
        art_layout.addRow("Rotation (°):", self.slider_rot)
        self.slider_scale = self._make_slider(20, 300, 125)
        art_layout.addRow("Scale (% - Scroll):", self.slider_scale)
        self.slider_x = self._make_slider(-350, 350, 0)
        art_layout.addRow("X Offset (Drag Art):", self.slider_x)
        self.slider_y = self._make_slider(-350, 350, -60)
        art_layout.addRow("Y Offset (Drag Art):", self.slider_y)

        self.chk_invert = QCheckBox("Invert Polarity (Negative - 'I')")
        self.chk_invert.stateChanged.connect(self.on_adjustment_change)
        art_layout.addRow("", self.chk_invert)

        self.tabs.addTab(tab_art, "🎨 Art")

        # Text Box Tabs
        cb = self.on_adjustment_change
        self.editor_name = TextBoxSettingsWidget(78, 45, 25, 580, 115, cb, max_size=180)
        self.tabs.addTab(self.editor_name, "Name")

        self.editor_cost = TextBoxSettingsWidget(78, 590, 25, 705, 115, cb, max_size=180)
        self.tabs.addTab(self.editor_cost, "Cost")

        self.editor_type = TextBoxSettingsWidget(42, 45, 135, 350, 195, cb, max_size=140)
        self.tabs.addTab(self.editor_type, "Type")

        self.editor_rules = TextBoxSettingsWidget(28, 45, 760, 705, 995, cb, max_size=70)
        self.tabs.addTab(self.editor_rules, "Rules")

        self.editor_pt = TextBoxSettingsWidget(68, 560, 920, 705, 995, cb, max_size=160)
        self.tabs.addTab(self.editor_pt, "P/T")

        self.tabs.currentChanged.connect(self.on_tab_changed)
        editor_layout.addWidget(self.tabs)

        # On-Screen Speedrun Hotkey Reference Card
        cheat_sheet = QLabel(
            "<b>⚡ Speedrun Shortcuts:</b><br>"
            "• <b>Space</b> / <b>Ctrl+Enter</b>: Save & Next Card<br>"
            "• <b>Tab</b> / <b>Shift+Tab</b>: Cycle Selection (Art/Boxes)<br>"
            "• <b>Arrows</b> (<b>Shift+Arrows</b>): Nudge 1px (10px)<br>"
            "• <b>Scroll Wheel</b>: Scale Art or Change Font Size<br>"
            "• <b>1 / 2</b>: Set Font to Arial / Times New Roman<br>"
            "• <b>I</b>: Invert Art Polarity<br>"
            "• <b>Ctrl+F</b>: Search Card by Name"
        )
        cheat_sheet.setStyleSheet(
            "background: #2b2b2b; color: #ddd; padding: 10px; border-radius: 6px; font-size: 13px; line-height: 140%;"
        )
        editor_layout.addWidget(cheat_sheet)

        btn_back_crop = QPushButton("◀ Back to Recrop")
        btn_back_crop.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_back_crop.clicked.connect(lambda: self.stack.setCurrentIndex(1))
        editor_layout.addWidget(btn_back_crop)

        self.btn_save_next = QPushButton("💾 Save & Next (Space) ▶")
        self.btn_save_next.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_save_next.setStyleSheet(
            "background-color: #198754; color: white; font-size: 16px; font-weight: bold; padding: 12px;"
        )
        self.btn_save_next.clicked.connect(self.save_and_next)
        editor_layout.addWidget(self.btn_save_next)

        construct_layout.addWidget(editor_panel, stretch=2)
        self.stack.addWidget(self.page_construct)

    def _make_slider(self, min_v, max_v, def_v):
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(min_v, max_v)
        s.setValue(def_v)
        s.valueChanged.connect(self.on_adjustment_change)
        return s

    def set_crop_mode(self, mode: str):
        self.crop_canvas.mode = mode
        self.btn_mode_rect.setChecked(mode == "rect")
        self.btn_mode_poly.setChecked(mode == "poly")
        self.crop_canvas.update()

    def reset_crop_canvas(self):
        self.crop_canvas.rect_start = None
        self.crop_canvas.rect_current = None
        self.crop_canvas.drag_start_pos = None
        self.crop_canvas.is_dragging = False
        self.crop_canvas.poly_points = []
        self.crop_canvas.update()

    def on_tab_changed(self, idx: int):
        tab_elem_map = {0: "art", 1: "name", 2: "cost", 3: "type", 4: "rules", 5: "pt"}
        self.card_canvas.selected_elem = tab_elem_map.get(idx, "name")
        self.card_canvas.update()

    def sync_tab_from_canvas(self, elem: str):
        elem_tab_map = {"art": 0, "name": 1, "cost": 2, "type": 3, "rules": 4, "pt": 5}
        idx = elem_tab_map.get(elem, 1)
        self.tabs.blockSignals(True)
        self.tabs.setCurrentIndex(idx)
        self.tabs.blockSignals(False)

    def set_element_coords(self, elem: str, left: int, top: int, right: int, bottom: int):
        w_map = {
            "name": self.editor_name,
            "cost": self.editor_cost,
            "type": self.editor_type,
            "rules": self.editor_rules,
            "pt": self.editor_pt,
        }
        widget = w_map.get(elem)
        if widget:
            for slider, val in [
                (widget.slider_left, left),
                (widget.slider_top, top),
                (widget.slider_right, right),
                (widget.slider_bottom, bottom),
            ]:
                slider.blockSignals(True)
                slider.setValue(val)
                slider.blockSignals(False)
            self.on_adjustment_change()

    def load_card(self, idx: int):
        if idx < 0 or idx >= len(self.df):
            return
        self.current_idx = idx
        row = self.df.iloc[idx].to_dict()
        name = row.get("Name of the card", "")
        status = row.get("processed_status", "Pending")
        is_done = str(status).strip().lower() == "done"
        has_pt = bool(str(row.get("Power / Toughness", "")).strip())

        self.card_canvas.has_pt = has_pt
        self.tabs.setTabEnabled(5, has_pt)

        pending_count = (self.df["processed_status"].str.strip().str.lower() != "done").sum()
        self.lbl_status.setText(
            f"Card {idx + 1} / {len(self.df)}: <b>{name}</b> ({status}) — <i>{pending_count} Remaining</i>"
        )
        self.spin_jump.blockSignals(True)
        self.spin_jump.setValue(idx + 1)
        self.spin_jump.blockSignals(False)
        self.chk_invert.blockSignals(True)
        self.chk_invert.setChecked(str(row.get("invert_art", "False")).lower() == "true")
        self.chk_invert.blockSignals(False)

        self.art_search_input.setText(name.split(" // ")[0])

        if hasattr(self, "search_card_input") and not self.search_card_input.hasFocus():
            self.search_card_input.blockSignals(True)
            self.search_card_input.setText(name)
            self.search_card_input.blockSignals(False)

        boxes = [
            ("name", self.editor_name, 78),
            ("cost", self.editor_cost, 78),
            ("type", self.editor_type, 42),
            ("rules", self.editor_rules, 28),
            ("pt", self.editor_pt, 68),
        ]

        # Use smart layout calculation for pending cards
        smart_layout = compute_smart_card_layout(row)

        for prefix, widget, def_sz in boxes:
            font_name = row.get(f"{prefix}_font", "Arial")
            bold = str(row.get(f"{prefix}_bold", "True")).lower() == "true"
            size = int(float(row.get(f"{prefix}_size", def_sz)))

            if is_done and f"{prefix}_left" in row and row[f"{prefix}_left"] != "":
                left = int(float(row[f"{prefix}_left"]))
                top = int(float(row[f"{prefix}_top"]))
                right = int(float(row[f"{prefix}_right"]))
                bottom = int(float(row[f"{prefix}_bottom"]))
            else:
                left, top, right, bottom, smart_size = smart_layout[prefix]
                size = smart_size

            widget.set_settings(
                font_name=font_name,
                bold=bold,
                size=size,
                left=left,
                top=top,
                right=right,
                bottom=bottom,
            )

        # Baseline art values for pending cards
        def_scale = 1.0 if is_done else 1.25
        def_y_off = 0 if is_done else -60

        self.slider_bright.setValue(int(float(row.get("brightness", 1.0)) * 100))
        self.slider_contrast.setValue(int(float(row.get("contrast", 2.2)) * 100))
        self.slider_rot.setValue(int(float(row.get("rotation", 0))))
        self.slider_scale.setValue(int(float(row.get("scale", def_scale)) * 100))
        self.slider_x.setValue(int(float(row.get("x_offset", 0))))
        self.slider_y.setValue(int(float(row.get("y_offset", def_y_off))))

        cropped_path = row.get("cropped_image_path", "")
        if cropped_path and os.path.exists(cropped_path):
            self.cropped_art_image = Image.open(cropped_path).convert("RGB")
            src = find_source_image(name)
            if src:
                self.raw_source_image = Image.open(src)
                self.crop_canvas.load_image(self.raw_source_image)
            self.stack.setCurrentIndex(2)
            self.update_live_preview()
            return

        source_path = find_source_image(name)
        if not source_path:
            self.lbl_missing_title.setText(f"No image found for '<b>{name}</b>' in ./images/")
            self.stack.setCurrentIndex(0)
            return

        self.raw_source_image = Image.open(source_path)
        self.crop_canvas.load_image(self.raw_source_image)
        self.stack.setCurrentIndex(1)

    def browse_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select Image", IMAGES_DIR, "Images (*.png *.jpg *.jpeg *.webp)")
        if path:
            self.set_source_image(Image.open(path))

    def set_source_image(self, raw: Image.Image, credit: str = ""):
        """Saves new source art for the current card as ./images/<name>.png and opens the cropper."""
        name = self.df.iloc[self.current_idx].get("Name of the card", "")
        self.df.at[self.current_idx, "art_credit"] = credit
        if raw.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            raw = raw.convert("RGB")
        # Always .png, which find_source_image checks first, so new art replaces any older file
        dest = os.path.join(IMAGES_DIR, f"{get_safe_filename(name)}.png")
        raw.save(dest, "PNG")
        self.raw_source_image = raw
        self.crop_canvas.load_image(raw)
        self.stack.setCurrentIndex(1)

    def paste_image(self):
        img = image_from_mime(QApplication.clipboard().mimeData())
        if img is None:
            QMessageBox.information(
                self, "Paste Image",
                "There's no image on the clipboard. In your browser, right-click an image and choose 'Copy Image'.",
            )
            return
        self.set_source_image(img)

    def dragEnterEvent(self, event):
        if event.mimeData().hasImage() or event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        img = image_from_mime(event.mimeData())
        if img is None:
            QMessageBox.warning(self, "Drop Image", "Couldn't read an image from what was dropped.")
            return
        event.acceptProposedAction()
        self.set_source_image(img)

    def art_query(self) -> str:
        query = self.art_search_input.text().strip()
        return query or self.df.iloc[self.current_idx].get("Name of the card", "").split(" // ")[0]

    def search_art(self):
        QDesktopServices.openUrl(QUrl(ART_SEARCH_URL + quote_plus(self.art_query())))

    def find_art(self):
        dialog = ArtSearchDialog(self.art_query(), self)
        if dialog.exec() and dialog.chosen_image is not None:
            self.set_source_image(dialog.chosen_image, credit=dialog.chosen_credit)
        dialog.deleteLater()

    # Card style
    def update_style_swatches(self):
        for btn, key in ((self.btn_paper, "paper"), (self.btn_ink, "ink")):
            colour = QColor(self.style[key])
            text = "#000000" if colour.lightness() > 128 else "#FFFFFF"
            btn.setStyleSheet(
                f"background: {colour.name()}; color: {text}; border: 1px solid #888; padding: 4px 12px;"
            )

    def pick_style_colour(self, key: str):
        for i, (_, hex_value) in enumerate(STYLE_PRESETS):
            QColorDialog.setCustomColor(i, QColor(hex_value))
        title = "Paper Colour" if key == "paper" else "Ink Colour"
        colour = QColorDialog.getColor(QColor(self.style[key]), self, title)
        if colour.isValid():
            self.style[key] = colour.name().upper()
            self.on_style_changed()

    def on_style_changed(self):
        self.style["grain"] = self.chk_grain.isChecked()
        self.style["toner_noise"] = self.chk_toner_noise.isChecked()
        save_style(self.style)
        self.update_style_swatches()
        self.render_timer.start()
        self.statusBar().showMessage(
            "Style saved for all cards. Cards you've already saved keep their old look until re-rendered: "
            f"card_gen.py --list {self.list_name}",
            10000,
        )

    # Card lists
    def refresh_list_combo(self):
        self.combo_list.blockSignals(True)
        self.combo_list.clear()
        self.combo_list.addItems(available_lists())
        self.combo_list.setCurrentText(self.list_name)
        self.combo_list.blockSignals(False)

    def on_list_selected(self, list_name: str):
        if list_name and list_name != self.list_name:
            self.switch_list(list_name)

    def switch_list(self, list_name: str):
        self.list_name = list_name
        self.input_csv, self.output_csv = list_paths(list_name)
        self.df = self.load_dataset()
        self.settings.setValue("last_list", list_name)
        self.setWindowTitle(f"MTG Playtest Card Studio — {list_name}")

        self.spin_jump.blockSignals(True)
        self.spin_jump.setMaximum(max(1, len(self.df)))
        self.spin_jump.blockSignals(False)
        card_names = [str(n).strip() for n in self.df["Name of the card"] if str(n).strip()]
        self.card_completer.setModel(QStringListModel(card_names, self.card_completer))

        self.refresh_list_combo()
        self.load_card(self.find_first_pending_idx())

    def open_import_dialog(self):
        dialog = ImportListDialog(self)
        if dialog.exec() and dialog.result_info:
            self.switch_list(dialog.result_info["list_name"])

    def accept_no_crop(self):
        if not self.raw_source_image:
            return
        self.cropped_art_image = self.raw_source_image.copy()
        self.crop_metadata = {"mode": "none"}
        self.save_cropped_raw_art()
        self.stack.setCurrentIndex(2)
        self.update_live_preview()

    def finish_crop(self):
        cropped, meta = self.crop_canvas.get_cropped_image()
        if cropped:
            self.cropped_art_image = cropped
            self.crop_metadata = meta
            self.save_cropped_raw_art()
            self.stack.setCurrentIndex(2)
            self.update_live_preview()

    def save_cropped_raw_art(self):
        name = self.df.iloc[self.current_idx].get("Name of the card", "")
        safe = get_safe_filename(name)
        crop_path = os.path.join(CROPPED_DIR, f"{safe}_cropped.png")
        self.cropped_art_image.save(crop_path, "PNG")
        self.df.at[self.current_idx, "cropped_image_path"] = crop_path
        self.df.at[self.current_idx, "crop_data"] = json.dumps(self.crop_metadata)

    def on_adjustment_change(self):
        self.render_timer.start()

    def update_live_preview(self):
        if not self.cropped_art_image:
            return

        row = self.df.iloc[self.current_idx].to_dict()
        full_card = render_full_card(
            row=row,
            art_image=self.cropped_art_image,
            cfg_name=self.editor_name.get_settings(),
            cfg_cost=self.editor_cost.get_settings(),
            cfg_type=self.editor_type.get_settings(),
            cfg_rules=self.editor_rules.get_settings(),
            cfg_pt=self.editor_pt.get_settings(),
            brightness=self.slider_bright.value() / 100.0,
            contrast=self.slider_contrast.value() / 100.0,
            rotation=float(self.slider_rot.value()),
            scale=self.slider_scale.value() / 100.0,
            x_offset=self.slider_x.value(),
            y_offset=self.slider_y.value(),
            invert_art=self.chk_invert.isChecked(),
            style=self.style,
        )

        data = full_card.tobytes("raw", "RGB")
        qimg = QImage(data, CARD_WIDTH, CARD_HEIGHT, 3 * CARD_WIDTH, QImage.Format.Format_RGB888)
        pix = QPixmap.fromImage(qimg)
        self.card_canvas.set_pixmap(pix)

    def save_and_next(self):
        row = self.df.iloc[self.current_idx].to_dict()
        name = row.get("Name of the card", "")
        safe = get_safe_filename(name)

        cfg_name = self.editor_name.get_settings()
        cfg_cost = self.editor_cost.get_settings()
        cfg_type = self.editor_type.get_settings()
        cfg_rules = self.editor_rules.get_settings()
        cfg_pt = self.editor_pt.get_settings()

        final_card = render_full_card(
            row=row,
            art_image=self.cropped_art_image,
            cfg_name=cfg_name,
            cfg_cost=cfg_cost,
            cfg_type=cfg_type,
            cfg_rules=cfg_rules,
            cfg_pt=cfg_pt,
            brightness=self.slider_bright.value() / 100.0,
            contrast=self.slider_contrast.value() / 100.0,
            rotation=float(self.slider_rot.value()),
            scale=self.slider_scale.value() / 100.0,
            x_offset=self.slider_x.value(),
            y_offset=self.slider_y.value(),
            invert_art=self.chk_invert.isChecked(),
            style=self.style,
        )
        out_png = os.path.join(PLAYTEST_CARDS_DIR, f"{safe}.png")
        final_card.save(out_png, "PNG")

        boxes = [
            ("name", cfg_name),
            ("cost", cfg_cost),
            ("type", cfg_type),
            ("rules", cfg_rules),
            ("pt", cfg_pt),
        ]
        for prefix, cfg in boxes:
            for k, v in cfg.items():
                self.df.at[self.current_idx, f"{prefix}_{k}"] = str(v)

        self.df.at[self.current_idx, "brightness"] = str(self.slider_bright.value() / 100.0)
        self.df.at[self.current_idx, "contrast"] = str(self.slider_contrast.value() / 100.0)
        self.df.at[self.current_idx, "rotation"] = str(self.slider_rot.value())
        self.df.at[self.current_idx, "scale"] = str(self.slider_scale.value() / 100.0)
        self.df.at[self.current_idx, "x_offset"] = str(self.slider_x.value())
        self.df.at[self.current_idx, "y_offset"] = str(self.slider_y.value())
        self.df.at[self.current_idx, "invert_art"] = str(self.chk_invert.isChecked())
        self.df.at[self.current_idx, "processed_status"] = "Done"

        self.df.to_csv(self.output_csv, index=False, encoding="utf-8-sig")
        self.next_card()

    def next_card(self):
        if self.chk_skip_done.isChecked():
            next_idx = None
            for i in range(self.current_idx + 1, len(self.df)):
                if str(self.df.iloc[i].get("processed_status", "")).strip().lower() != "done":
                    next_idx = i
                    break

            if next_idx is not None:
                self.load_card(next_idx)
                return

            earlier_idx = None
            for i in range(0, self.current_idx):
                if str(self.df.iloc[i].get("processed_status", "")).strip().lower() != "done":
                    earlier_idx = i
                    break

            if earlier_idx is not None:
                QMessageBox.information(self, "Notice", "No unfinished cards ahead. Looping back to earlier unfinished cards.")
                self.load_card(earlier_idx)
                return

            QMessageBox.information(self, "Complete", "All cards in the cube have been marked Done!")
        else:
            if self.current_idx < len(self.df) - 1:
                self.load_card(self.current_idx + 1)
            else:
                QMessageBox.information(self, "Complete", "You have reached the end of the cube list!")

    def prev_card(self):
        if self.chk_skip_done.isChecked():
            prev_idx = None
            for i in range(self.current_idx - 1, -1, -1):
                if str(self.df.iloc[i].get("processed_status", "")).strip().lower() != "done":
                    prev_idx = i
                    break
            if prev_idx is not None:
                self.load_card(prev_idx)
                return

            if self.current_idx > 0:
                self.load_card(self.current_idx - 1)
        else:
            if self.current_idx > 0:
                self.load_card(self.current_idx - 1)

    def focus_search_input(self):
        self.search_card_input.setFocus()
        self.search_card_input.selectAll()

    def find_card_by_name(self, query: str) -> int | None:
        query = query.strip().lower()
        if not query:
            return None

        names = self.df["Name of the card"].astype(str).str.strip().tolist()

        # 1. Exact match (case-insensitive)
        for idx, name in enumerate(names):
            if name.lower() == query:
                return idx

        # 2. Split face match (e.g. 'Fire // Ice' -> 'Fire' or 'Ice')
        for idx, name in enumerate(names):
            faces = [f.strip().lower() for f in name.split("//")]
            if query in faces:
                return idx

        # 3. Starts-with match
        for idx, name in enumerate(names):
            if name.lower().startswith(query):
                return idx

        # 4. Substring / contains match
        for idx, name in enumerate(names):
            if query in name.lower():
                return idx

        return None

    def go_to_card_by_name(self, card_name: str | None = None):
        if not card_name:
            card_name = self.search_card_input.text().strip()
        if not card_name:
            return

        idx = self.find_card_by_name(card_name)
        if idx is not None:
            self.load_card(idx)
            self.search_card_input.blockSignals(True)
            self.search_card_input.setText(self.df.iloc[idx].get("Name of the card", ""))
            self.search_card_input.selectAll()
            self.search_card_input.blockSignals(False)
        else:
            QMessageBox.information(
                self,
                "Card Not Found",
                f"Could not find any card matching:\n'{card_name}'",
            )

    # Global Key Handler (Speedrun Hotkeys)
    def eventFilter(self, source, event):
        if event.type() == QEvent.Type.KeyPress:
            # Let text input controls process typing, spaces, arrows, and shortcuts directly
            if isinstance(source, (QLineEdit, QPlainTextEdit)) or QApplication.activeModalWidget() is not None:
                return super().eventFilter(source, event)

            if self.stack.currentIndex() == 2:
                # 1. Space or Ctrl+Enter -> Save & Next
                if event.key() == Qt.Key.Key_Space or (
                    event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and (event.modifiers() & Qt.KeyboardModifier.ControlModifier)
                ):
                    self.save_and_next()
                    return True

                # 2. Tab / Shift+Tab -> Cycle elements
                if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                    backwards = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or (event.key() == Qt.Key.Key_Backtab)
                    elems = ["art", "name", "cost", "type", "rules"]
                    if self.card_canvas.has_pt:
                        elems.append("pt")
                    cur = self.card_canvas.selected_elem
                    cur_idx = elems.index(cur) if cur in elems else 0
                    nxt_idx = (cur_idx - 1) % len(elems) if backwards else (cur_idx + 1) % len(elems)
                    next_elem = elems[nxt_idx]
                    self.card_canvas.selected_elem = next_elem
                    self.sync_tab_from_canvas(next_elem)
                    self.card_canvas.update()
                    return True

                # 3. Arrow Keys -> Nudge
                if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
                    step = 10 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1
                    dx = step if event.key() == Qt.Key.Key_Right else (-step if event.key() == Qt.Key.Key_Left else 0)
                    dy = step if event.key() == Qt.Key.Key_Down else (-step if event.key() == Qt.Key.Key_Up else 0)

                    elem = self.card_canvas.selected_elem
                    if elem == "art":
                        self.slider_x.setValue(self.slider_x.value() + dx)
                        self.slider_y.setValue(self.slider_y.value() + dy)
                    else:
                        rect = self.card_canvas.get_element_rect(elem)
                        if rect:
                            l, t, r, b = rect
                            self.set_element_coords(elem, l + dx, t + dy, r + dx, b + dy)
                    self.card_canvas.update()
                    return True

                # 4. Invert Art ('I')
                if event.key() == Qt.Key.Key_I:
                    self.chk_invert.setChecked(not self.chk_invert.isChecked())
                    return True

                # 5. Font Toggle (1: Arial, 2: Times New Roman)
                if event.key() in (Qt.Key.Key_1, Qt.Key.Key_2):
                    font_target = "Arial" if event.key() == Qt.Key.Key_1 else "Times New Roman"
                    w_map = {
                        "name": self.editor_name,
                        "cost": self.editor_cost,
                        "type": self.editor_type,
                        "rules": self.editor_rules,
                        "pt": self.editor_pt,
                    }
                    widget = w_map.get(self.card_canvas.selected_elem)
                    if widget:
                        widget.combo_font.setCurrentText(font_target)
                    return True

        return super().eventFilter(source, event)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MTG Playtest Card Studio")
    parser.add_argument("--list", help="Card list to open (default: the last one you had open)")
    args, qt_args = parser.parse_known_args()

    app = QApplication(sys.argv[:1] + qt_args)
    app.aboutToQuit.connect(wait_for_background_jobs)
    last_list = QSettings("zeta-cube", "card-studio").value("last_list", DEFAULT_LIST)
    list_name = args.list or (last_list if last_list in available_lists() else DEFAULT_LIST)
    window = CardEditorApp(list_name)
    window.show()
    sys.exit(app.exec())