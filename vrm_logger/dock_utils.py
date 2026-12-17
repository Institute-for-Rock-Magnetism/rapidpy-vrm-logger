"""Reusable UMN Soft dock widgets, title bars, layout menu, and QSettings persistence."""

from __future__ import annotations

from typing import Callable, Sequence

from PySide6 import QtCore, QtGui, QtWidgets

from rapidpy_common.docks import (
    DockTitleBar as UmnDockTitleBar,
    create_dock_host,
    make_dock_widget,
    populate_panels_menu,
    refresh_dock_title_bars,
)

SETTINGS_ORG: str = "RapidPy"
SETTINGS_APP: str = "VRM Logger"
LAYOUT_VERSION: int = 1

LAYOUT_KEY_VERSION: str = "layout/umn_soft/version"
LAYOUT_KEY_LIVE: str = "layout/umn_soft/live"
LAYOUT_SIDEBAR_OPEN = "layout/umn_soft/history_sidebar_open"
LAYOUT_SIDEBAR_WIDTH = "layout/umn_soft/history_sidebar_width"
LAYOUT_KEY_LIVE_VERSION: str = "layout/umn_soft/live_version"
LAYOUT_KEY_HISTORY: str = "layout/umn_soft/history"
LAYOUT_KEY_HISTORY_VERSION: str = "layout/umn_soft/history_version"
LAYOUT_KEY_GEOMETRY: str = "layout/umn_soft/geometry"
LAYOUT_KEY_HISTORY_GEOMETRY: str = "layout/umn_soft/history_geometry"
PLOT_MODE_KEY_LIVE: str = "plot/umn_soft/live_mode"
PLOT_MODE_KEY_HISTORY: str = "plot/umn_soft/history_mode"


def make_layout_settings() -> QtCore.QSettings:
    """Return the QSettings store used for UMN Soft dock layouts."""
    return QtCore.QSettings(SETTINGS_ORG, SETTINGS_APP)


def _to_byte_array(value: object) -> QtCore.QByteArray:
    if isinstance(value, QtCore.QByteArray):
        return value
    if isinstance(value, (bytes, bytearray)):
        return QtCore.QByteArray(bytes(value))
    return QtCore.QByteArray()


def _parse_version(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def save_dock_layout(
    dock_window: QtWidgets.QMainWindow,
    state_key: str,
    version_key: str,
    *,
    settings: QtCore.QSettings | None = None,
    geometry_widget: QtWidgets.QWidget | None = None,
    geometry_key: str | None = None,
    version: int = LAYOUT_VERSION,
) -> None:
    """Persist dock layout state, version, and optional window geometry."""
    store = settings if settings is not None else make_layout_settings()
    store.setValue(LAYOUT_KEY_VERSION, int(version))
    store.setValue(version_key, int(version))
    store.setValue(state_key, dock_window.saveState(int(version)))
    if geometry_widget is not None and geometry_key:
        store.setValue(geometry_key, geometry_widget.saveGeometry())
    store.sync()


def restore_dock_layout(
    dock_window: QtWidgets.QMainWindow,
    state_key: str,
    version_key: str,
    *,
    settings: QtCore.QSettings | None = None,
    geometry_widget: QtWidgets.QWidget | None = None,
    geometry_key: str | None = None,
    version: int = LAYOUT_VERSION,
) -> bool:
    """Restore dock layout state if the stored layout version matches ``version``.

    Discards stale state when the stored version is missing or mismatched.
    """
    store = settings if settings is not None else make_layout_settings()

    overall_ver = _parse_version(store.value(LAYOUT_KEY_VERSION)) if store.contains(LAYOUT_KEY_VERSION) else version
    stored_ver = _parse_version(store.value(version_key)) if store.contains(version_key) else None

    if stored_ver != version or overall_ver != version:
        # Discard stale state for this view so future startups stay clean.
        discarded = False
        for key in (state_key, version_key, geometry_key):
            if key and store.contains(key):
                store.remove(key)
                discarded = True
        if discarded:
            store.sync()
        return False

    state = _to_byte_array(store.value(state_key))
    if state.isEmpty():
        return False

    if geometry_widget is not None and geometry_key and store.contains(geometry_key):
        geom = _to_byte_array(store.value(geometry_key))
        if not geom.isEmpty():
            geometry_widget.restoreGeometry(geom)

    restored = dock_window.restoreState(state, int(version))
    if not restored:
        store.remove(state_key)
        store.remove(version_key)
        store.sync()
    return restored


def make_layout_menu_button(
    parent: QtWidgets.QWidget,
    *,
    docks: Sequence[QtWidgets.QDockWidget] = (),
    on_reset: Callable[[], None] | None = None,
) -> tuple[QtWidgets.QPushButton, QtWidgets.QMenu, QtWidgets.QMenu, QtGui.QAction]:
    """Create a header 'Layout' dropdown button with a 'Panels' submenu and 'Reset layout'."""
    btn = QtWidgets.QPushButton("Layout", parent)
    btn.setObjectName("layoutMenuBtn")
    btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
    btn.setToolTip("Show/hide panels or reset the panel layout to defaults")

    menu = QtWidgets.QMenu(btn)
    menu.setObjectName("layoutMenu")
    panels_menu = menu.addMenu("Panels")
    panels_menu.setObjectName("panelsSubmenu")
    menu.addSeparator()
    reset_action = menu.addAction("Reset layout")
    if on_reset is not None:
        reset_action.triggered.connect(on_reset)

    populate_panels_menu(panels_menu, docks)
    btn.setMenu(menu)
    return btn, menu, panels_menu, reset_action


__all__ = [
    "LAYOUT_KEY_GEOMETRY",
    "LAYOUT_KEY_HISTORY",
    "LAYOUT_KEY_HISTORY_GEOMETRY",
    "LAYOUT_KEY_HISTORY_VERSION",
    "LAYOUT_KEY_LIVE",
    "LAYOUT_KEY_LIVE_VERSION",
    "LAYOUT_KEY_VERSION",
    "LAYOUT_VERSION",
    "PLOT_MODE_KEY_HISTORY",
    "PLOT_MODE_KEY_LIVE",
    "SETTINGS_APP",
    "SETTINGS_ORG",
    "UmnDockTitleBar",
    "create_dock_host",
    "make_dock_widget",
    "make_layout_menu_button",
    "make_layout_settings",
    "populate_panels_menu",
    "refresh_dock_title_bars",
    "restore_dock_layout",
    "save_dock_layout",
]
