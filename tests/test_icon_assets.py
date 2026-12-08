import struct
from pathlib import Path

from PySide6 import QtGui, QtSvg


ASSETS = Path(__file__).resolve().parents[1] / "assets"


def test_ico_contains_png_images_at_all_sizes():
    icon = (ASSETS / "vrm_icon.ico").read_bytes()
    reserved, icon_type, count = struct.unpack_from("<HHH", icon)
    assert (reserved, icon_type) == (0, 1)

    entry = struct.Struct("<BBBBHHII")
    directory_end = 6 + count * entry.size
    sizes = []
    for width, height, _, _, _, _, length, offset in entry.iter_unpack(icon[6:directory_end]):
        assert width == height
        size = width or 256
        sizes.append(size)
        assert directory_end <= offset <= offset + length <= len(icon)
        payload = icon[offset:offset + length]
        assert payload.startswith(b"\x89PNG\r\n\x1a\n")
        image = QtGui.QImage.fromData(payload, "PNG")
        assert (image.width(), image.height()) == (size, size)

    assert sorted(sizes) == [16, 20, 24, 32, 40, 48, 64, 128, 256]


def test_icon_png_has_expected_size_and_transparent_corner():
    image = QtGui.QImage(str(ASSETS / "vrm_icon.png"))
    assert (image.width(), image.height()) == (1024, 1024)
    assert image.pixelColor(0, 0).alpha() == 0


def test_icon_svg_is_valid():
    renderer = QtSvg.QSvgRenderer(str(ASSETS / "vrm_icon.svg"))
    assert renderer.isValid()
