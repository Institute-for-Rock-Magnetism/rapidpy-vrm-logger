from __future__ import annotations

import sys
from pathlib import Path

from PySide6 import QtCore, QtGui

RAPIDPY_ROOT = Path(__file__).resolve().parents[2]
if str(RAPIDPY_ROOT) not in sys.path:
    sys.path.insert(0, str(RAPIDPY_ROOT))

from rapidpy_common.app_icon import TileStyle, generate_icon_files, generate_icns, run_icon_cli

ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
TILE = TileStyle(
    start_color="#963345",
    end_color="#782031",
    corner_radius_ratio=0.25,
    border_color="#FBF7F2",
    border_opacity=0.14,
    border_width_ratio=3.0 / 256.0,
)
FILL_RATIO = 0.78
SMALL_FILL_RATIO = 0.83


def draw_glyph(painter: QtGui.QPainter, size: float, stroke_scale: float) -> None:
    # Subtle t=0 vertical reference bar.
    ref_col = QtGui.QColor("#FBF7F2")
    ref_col.setAlphaF(0.24)
    ref_pen = QtGui.QPen(ref_col, 36.0 * stroke_scale, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap)
    painter.setPen(ref_pen)
    painter.drawLine(QtCore.QPointF(184, 132), QtCore.QPointF(184, 892))

    curves = (
        ("#F2C75C", (184, 216), (392, 232), (536, 440), (888, 480)),
        ("#FBF7F2", (184, 512), (408, 520), (560, 632), (888, 648)),
        ("#86A68F", (184, 808), (432, 808), (576, 824), (888, 824)),
    )
    dot_r = 68.0 * min(1.22, 0.88 + 0.12 * stroke_scale)
    for hex_color, p0, c1, c2, p3 in curves:
        color = QtGui.QColor(hex_color)
        pen = QtGui.QPen(color, 92.0 * stroke_scale, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        path = QtGui.QPainterPath(QtCore.QPointF(*p0))
        path.cubicTo(QtCore.QPointF(*c1), QtCore.QPointF(*c2), QtCore.QPointF(*p3))
        painter.drawPath(path)

        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QtCore.QPointF(*p0), dot_r, dot_r)


def draw_icon(glyph_png: Path | None, output_png: Path, output_ico: Path) -> None:
    generate_icon_files(
        output_png=output_png,
        output_ico=output_ico,
        tile=TILE,
        glyph_drawer=draw_glyph,
        ico_sizes=ICO_SIZES,
        fill_ratio=FILL_RATIO,
        small_fill_ratio=SMALL_FILL_RATIO,
        optical_strength=0.15,
    )


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    return run_icon_cli(
        output_png=root / "assets" / "vrm_icon.png",
        output_ico=root / "assets" / "vrm_icon.ico",
        output_icns=root / "assets" / "vrm_icon.icns",
        iconset_name="vrm",
        tile=TILE,
        glyph_drawer=draw_glyph,
        ico_sizes=ICO_SIZES,
        fill_ratio=FILL_RATIO,
        small_fill_ratio=SMALL_FILL_RATIO,
        optical_strength=0.15,
    )


if __name__ == "__main__":
    raise SystemExit(main())
