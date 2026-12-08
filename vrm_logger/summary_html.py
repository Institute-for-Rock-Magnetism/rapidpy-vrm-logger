"""Structured HTML/CSS renderer for VRM SessionReport in the UMN Soft palette."""

from __future__ import annotations

import html
import math
from datetime import datetime
from pathlib import Path
from typing import AbstractSet

from .designs.umn_soft import UmnSoftPalette
from .history import AxisStats, SessionReport

_SHORT_ID_LEN = 8
_MONO_STACK = "'Cascadia Mono', 'Consolas', 'SF Mono', 'Menlo', 'DejaVu Sans Mono', monospace"
_UI_STACK = "'Segoe UI', 'SF Pro Text', 'Helvetica Neue', Arial, sans-serif"

_ENG_PREFIXES: tuple[tuple[float, str], ...] = (
    (1e3, "k"),
    (1.0, ""),
    (1e-3, "m"),
    (1e-6, "\u00b5"),
    (1e-9, "n"),
    (1e-12, "p"),
)

SECTION_IDS: tuple[str, ...] = ("timing", "stats", "instrument", "file", "notes")


def format_eng(
    value: float | None,
    unit: str,
    *,
    signed: bool = False,
    sig_figs: int = 3,
) -> str:
    """Format a scalar with engineering prefix and sensible significant figures."""
    if value is None or not math.isfinite(value):
        return "\u2014"
    sign_flag = "+" if signed else ""
    if value == 0.0:
        prefix_sign = "+" if signed else ""
        return f"{prefix_sign}0\u00a0{unit}"

    abs_val = abs(value)
    if abs_val < 1e-12:
        return f"{value:{sign_flag}.{max(sig_figs - 1, 1)}e}\u00a0{unit}"

    chosen_idx = len(_ENG_PREFIXES) - 1
    for idx, (scale, _prefix) in enumerate(_ENG_PREFIXES):
        if abs_val >= scale:
            chosen_idx = idx
            break

    scale, prefix = _ENG_PREFIXES[chosen_idx]
    scaled = value / scale
    mag = abs(scaled)
    digits_before = int(math.floor(math.log10(mag))) + 1
    decimals = max(0, sig_figs - digits_before)

    # Promote prefix if rounding reaches 1000 (e.g. 999.96 mV -> 1.00 V).
    if round(mag, decimals) >= 1000.0 and chosen_idx > 0:
        chosen_idx -= 1
        scale, prefix = _ENG_PREFIXES[chosen_idx]
        scaled = value / scale
        mag = abs(scaled)
        digits_before = int(math.floor(math.log10(mag))) + 1
        decimals = max(0, sig_figs - digits_before)

    if abs(round(scaled, decimals)) == 0.0:
        scaled = 0.0
    return f"{scaled:{sign_flag}.{decimals}f}\u00a0{prefix}{unit}"


def format_duration_hms(seconds: float | None) -> str:
    """Format a duration as 'Xh YYm ZZs' / 'Ym ZZs' / 'Z.Z s'."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "\u2014"
    if seconds < 60.0:
        if seconds == 0.0:
            return "0 s"
        if seconds < 10.0:
            return f"{seconds:.2f} s"
        return f"{seconds:.1f} s"
    total_s = int(round(seconds))
    hours, rem = divmod(total_s, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def format_interval(seconds: float | None) -> str:
    """Format a sample interval in s or ms."""
    if seconds is None or not math.isfinite(seconds):
        return "\u2014"
    if 0.0 < abs(seconds) < 1.0:
        return format_eng(seconds, "s", signed=False, sig_figs=3)
    if seconds < 10.0:
        return f"{seconds:.2f}\u00a0s"
    if seconds < 100.0:
        return f"{seconds:.1f}\u00a0s"
    return f"{seconds:.0f}\u00a0s"


def format_local_datetime(dt: datetime | None) -> str:
    """Format a UTC datetime in local time."""
    if dt is None:
        return "\u2014"
    local_dt = dt.astimezone()
    return local_dt.strftime("%Y-%m-%d %H:%M:%S %Z").strip()


def _badge_colors(palette: UmnSoftPalette, tone: str) -> tuple[str, str, str]:
    if tone == "sage":
        return palette.badge_ok_bg, palette.badge_ok_text, palette.badge_ok_border
    if tone == "gold":
        return palette.badge_open_bg, palette.badge_open_text, palette.badge_open_border
    if tone == "rose":
        return palette.badge_unreadable_bg, palette.badge_unreadable_text, palette.badge_unreadable_border
    return palette.badge_neutral_bg, palette.badge_neutral_text, palette.badge_neutral_border


def _status_badge_info(status: str, outcome: str) -> tuple[str, str]:
    if status == "unreadable":
        return "Unreadable", "rose"
    if status == "open/interrupted":
        return "Open / Interrupted", "gold"
    if outcome in ("operator_stopped", "stopped"):
        return "Stopped", "sage"
    if outcome in ("error", "aborted"):
        return outcome.capitalize(), "rose"
    if outcome == "window_closed":
        return "Window Closed", "neutral"
    return (outcome or status or "Unknown"), "neutral"


def _checksum_badge_info(checksum_status: str) -> tuple[str, str]:
    raw = (checksum_status or "").strip()
    lower = raw.lower()
    if lower == "verified":
        return "Checksum: verified", "sage"
    if "appended since" in lower:
        return "Checksum: appended since", "gold"
    if "mismatch" in lower:
        return "Checksum: mismatch", "rose"
    return f"Checksum: {raw or 'unavailable'}", "neutral"


def _render_badge_cell(text: str, tone: str, palette: UmnSoftPalette, css_class: str = "") -> str:
    bg, fg, border = _badge_colors(palette, tone)
    cls_attr = f' class="{css_class}"' if css_class else ""
    return (
        f'<td{cls_attr} style="background-color:{bg}; color:{fg}; '
        f'border:1px solid {border}; padding:2px 8px; font-size:8.3pt; '
        f'font-weight:700; white-space:nowrap;">{html.escape(text)}</td>'
    )


def _render_section_header(
    section_id: str,
    title: str,
    palette: UmnSoftPalette,
    collapsed: bool,
) -> str:
    arrow = "&#9656;" if collapsed else "&#9662;"
    return (
        f'<table width="100%" cellspacing="0" cellpadding="0" style="margin-top:7px; margin-bottom:3px;">'
        f'<tr><td style="border-bottom:1px solid {palette.section_border}; padding-bottom:2px;">'
        f'<a href="toggle:{section_id}" style="text-decoration:none; color:{palette.maroon}; '
        f'font-size:8.2pt; font-weight:700; letter-spacing:0.8px;">'
        f'{arrow}&nbsp;{html.escape(title.upper())}</a>'
        f'</td></tr></table>'
    )


def _render_kv_rows(
    rows: list[tuple[str, str, bool]],
    palette: UmnSoftPalette,
) -> str:
    """Render compact key-value pairs. Third tuple item indicates monospace styling."""
    out = ['<table width="100%" cellspacing="0" cellpadding="1" style="margin-bottom:2px;">']
    for label, value, mono in rows:
        val_style = (
            f"font-family:{_MONO_STACK}; font-size:8.3pt; color:{palette.text_primary};"
            if mono
            else f"font-size:8.4pt; color:{palette.text_primary};"
        )
        out.append(
            f'<tr>'
            f'<td width="34%" valign="top" style="color:{palette.text_secondary}; '
            f'font-size:8.2pt; font-weight:600; padding:1px 8px 1px 2px; white-space:nowrap;">'
            f'{html.escape(label)}</td>'
            f'<td valign="top" style="{val_style} padding:1px 2px;">{html.escape(value)}</td>'
            f'</tr>'
        )
    out.append("</table>")
    return "".join(out)


def _render_axis_table(axes: tuple[AxisStats, ...], palette: UmnSoftPalette) -> str:
    axis_colors = {
        "x": palette.trace_x,
        "y": palette.trace_y,
        "z": palette.trace_z,
    }
    headers = (
        ("Axis", "left", True),
        ("Baseline", "right", True),
        ("Mean", "right", True),
        ("Std (noise)", "right", False),
        ("Drift / h", "right", True),
        ("\u0394 Baseline", "right", False),
        ("Min", "right", True),
        ("Max", "right", True),
    )
    out = [
        f'<table class="axis-stats-table" width="100%" cellspacing="0" cellpadding="3" '
        f'style="border:1px solid {palette.section_border}; background-color:{palette.table_bg}; '
        f'margin-top:2px; margin-bottom:2px;">',
        f'<tr style="background-color:{palette.table_header_bg};">',
    ]
    for title, align, nowrap in headers:
        nw = " white-space:nowrap;" if nowrap else ""
        out.append(
            f'<th align="{align}" style="color:{palette.text_secondary}; font-size:7.9pt; '
            f'font-weight:700; padding:3px 5px; border-bottom:1px solid {palette.section_border};{nw}">'
            f'{html.escape(title)}</th>'
        )
    out.append("</tr>")

    for idx, stats in enumerate(axes):
        row_bg = palette.table_alt_bg if idx % 2 == 1 else palette.table_bg
        trace_color = axis_colors.get(stats.axis.lower(), palette.maroon)
        border_bottom = (
            f"border-bottom:1px solid {palette.table_grid};" if idx < len(axes) - 1 else ""
        )
        num_style = (
            f"font-family:{_MONO_STACK}; font-size:8.1pt; color:{palette.text_primary}; "
            f"padding:4px 5px; white-space:nowrap; {border_bottom}"
        )
        swatch = (
            f'<span class="axis-swatch axis-{html.escape(stats.axis.lower())}" '
            f'style="background-color:{trace_color}; color:{trace_color}; '
            f'font-size:7.5pt;">&nbsp;&nbsp;</span>'
        )
        cells = (
            format_eng(stats.baseline_v, "V", signed=False, sig_figs=4),
            format_eng(stats.mean_v, "V", signed=False, sig_figs=4),
            format_eng(stats.std_v, "V", signed=False, sig_figs=3),
            format_eng(stats.drift_v_per_h, "V/h", signed=True, sig_figs=3),
            format_eng(stats.change_from_baseline_v, "V", signed=True, sig_figs=3),
            format_eng(stats.min_v, "V", signed=False, sig_figs=4),
            format_eng(stats.max_v, "V", signed=False, sig_figs=4),
        )
        out.append(f'<tr style="background-color:{row_bg};">')
        out.append(
            f'<td align="left" style="padding:4px 6px; white-space:nowrap; '
            f'font-weight:700; font-size:8.4pt; color:{palette.text_primary}; {border_bottom}">'
            f'{swatch}&nbsp;{html.escape(stats.axis.upper())}</td>'
        )
        for text in cells:
            out.append(f'<td align="right" style="{num_style}">{html.escape(text)}</td>')
        out.append("</tr>")

    out.append("</table>")
    return "".join(out)


def _format_calibration(calibration: dict) -> str:
    if not calibration:
        return "Unavailable"
    parts: list[str] = []
    preferred = ("x", "y", "z", "range_factor")
    ordered_keys = [k for k in preferred if k in calibration] + [
        k for k in sorted(calibration) if k not in preferred
    ]
    for key in ordered_keys:
        val = calibration[key]
        label = "Range" if key == "range_factor" else key.upper() if key in ("x", "y", "z") else str(key)
        if isinstance(val, float):
            formatted = f"{val:.6g}"
        else:
            formatted = str(val)
        parts.append(f"{label}={formatted}")
    return ", ".join(parts)


def _wrap_document(body: str, palette: UmnSoftPalette) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<style>"
        f"body {{ background-color:{palette.console_bg}; color:{palette.text_primary}; "
        f"font-family:{_UI_STACK}; font-size:8.8pt; margin:4px 6px; }}"
        f"a {{ color:{palette.maroon}; text-decoration:none; }}"
        "</style></head>"
        f"<body>{body}</body></html>"
    )


def render_session_report_html(
    report: SessionReport,
    palette: UmnSoftPalette,
    *,
    collapsed_sections: AbstractSet[str] = frozenset(),
) -> str:
    """Render a SessionReport dataclass into themed UMN Soft HTML."""
    short_id = report.session_id[:_SHORT_ID_LEN] if report.session_id else "No session ID"
    primary_path = report.csv_path or report.manifest_path
    file_label = primary_path.name if primary_path is not None else ""

    status_text, status_tone = _status_badge_info(report.status, report.outcome)
    checksum_text, checksum_tone = _checksum_badge_info(report.checksum_status)

    parts: list[str] = []

    # ---- Header line: short ID + file name + status & checksum badges ----
    id_line = f'<span style="font-family:{_MONO_STACK}; font-size:9.8pt; font-weight:700; color:{palette.maroon};">{html.escape(short_id)}</span>'
    if file_label:
        id_line += (
            f'&nbsp;&nbsp;<span style="font-size:8.6pt; color:{palette.text_secondary};">'
            f'{html.escape(file_label)}</span>'
        )
    badges_html = (
        '<table cellspacing="4" cellpadding="0"><tr>'
        + _render_badge_cell(status_text, status_tone, palette, css_class=f"badge-status badge-{status_tone}")
        + _render_badge_cell(checksum_text, checksum_tone, palette, css_class=f"badge-checksum badge-{checksum_tone}")
        + "</tr></table>"
    )
    parts.append(
        f'<table width="100%" cellspacing="0" cellpadding="0" '
        f'style="margin-bottom:4px; border-bottom:1px solid {palette.section_border}; padding-bottom:4px;">'
        f'<tr>'
        f'<td valign="middle" style="padding:2px 4px 4px 0px;">{id_line}</td>'
        f'<td align="right" valign="middle" style="padding:0px 0px 4px 4px;">{badges_html}</td>'
        f'</tr></table>'
    )

    # ---- Section 1: Timing ----
    timing_collapsed = "timing" in collapsed_sections
    parts.append(_render_section_header("timing", "Timing", palette, timing_collapsed))
    if not timing_collapsed:
        cfg_interval = format_interval(report.interval_s) if report.interval_s is not None else "\u2014"
        spacing = report.spacing_mode or "\u2014"
        if report.interval_s is not None and report.spacing_mode:
            cfg_text = f"{cfg_interval} ({spacing})"
        elif report.interval_s is not None:
            cfg_text = cfg_interval
        elif report.spacing_mode:
            cfg_text = spacing
        else:
            cfg_text = "Unavailable"
        parts.append(
            _render_kv_rows(
                [
                    ("Start (local)", format_local_datetime(report.start_utc), True),
                    ("End (local)", format_local_datetime(report.end_utc), True),
                    ("Duration", format_duration_hms(report.duration_s), True),
                    ("Samples", f"{report.sample_count:,}", True),
                    ("Mean interval", format_interval(report.mean_interval_s), True),
                    ("Configured interval & spacing", cfg_text, False),
                ],
                palette,
            )
        )

    # ---- Section 2: Baseline & Per-Axis Statistics ----
    stats_collapsed = "stats" in collapsed_sections
    parts.append(
        _render_section_header("stats", "Baseline & Per-Axis Statistics", palette, stats_collapsed)
    )
    if not stats_collapsed:
        parts.append(_render_axis_table(report.axes, palette))
        if report.sample_count == 0:
            parts.append(
                f'<div style="color:{palette.text_secondary}; font-size:8.2pt; padding:3px 2px;">'
                f'No measurement rows recorded; per-axis sample statistics are unavailable.</div>'
            )

    # ---- Section 3: Instrument & Calibration ----
    inst_collapsed = "instrument" in collapsed_sections
    parts.append(
        _render_section_header("instrument", "Instrument & Calibration", palette, inst_collapsed)
    )
    if not inst_collapsed:
        prov_text = report.provenance_kind or "Unavailable"
        inst_rows: list[tuple[str, str, bool]] = [
            ("Serial port", report.port or "Unavailable", True),
            ("Provenance", prov_text, False),
            ("Display unit", report.display_unit or "Unavailable", False),
            ("Calibration factors", _format_calibration(report.calibration), True),
        ]
        if report.provenance_statement:
            inst_rows.append(("Provenance note", str(report.provenance_statement), False))
        parts.append(_render_kv_rows(inst_rows, palette))

    # ---- Section 4: File & Integrity ----
    file_collapsed = "file" in collapsed_sections
    parts.append(_render_section_header("file", "File & Integrity", palette, file_collapsed))
    if not file_collapsed:
        file_rows: list[tuple[str, str, bool]] = [
            ("CSV path", str(report.csv_path) if report.csv_path is not None else "Unavailable", True),
            (
                "Manifest path",
                str(report.manifest_path) if report.manifest_path is not None else "None (open/interrupted)",
                True,
            ),
            ("Write mode", report.write_mode or "Unavailable", False),
            ("Outcome", report.outcome or report.status, False),
            ("Checksum", report.checksum_status or "unavailable", True),
        ]
        if report.session_id:
            file_rows.append(("Session ID", report.session_id, True))
        parts.append(_render_kv_rows(file_rows, palette))

    # ---- Section 5: Notes & Errors ----
    notes_list: list[str] = []
    seen_notes: set[str] = set()
    for note in (*report.notes, *( (report.reason,) if report.reason else () )):
        cleaned = str(note).strip()
        if cleaned and cleaned not in seen_notes:
            seen_notes.add(cleaned)
            notes_list.append(cleaned)

    notes_collapsed = "notes" in collapsed_sections
    parts.append(_render_section_header("notes", "Notes & Errors", palette, notes_collapsed))
    if not notes_collapsed:
        if not report.error and not notes_list:
            parts.append(
                f'<div style="color:{palette.text_secondary}; font-size:8.4pt; padding:2px 2px;">'
                f'No notes or errors recorded.</div>'
            )
        else:
            if report.error:
                bg, fg, border = _badge_colors(palette, "rose")
                parts.append(
                    f'<table width="100%" cellspacing="0" cellpadding="5" style="margin-bottom:4px;">'
                    f'<tr><td style="background-color:{bg}; color:{fg}; border:1px solid {border}; '
                    f'font-size:8.5pt;"><b>Session error:</b> {html.escape(str(report.error))}</td></tr></table>'
                )
            for note in notes_list:
                bg, fg, border = _badge_colors(palette, "gold")
                parts.append(
                    f'<table width="100%" cellspacing="0" cellpadding="5" style="margin-bottom:4px;">'
                    f'<tr><td style="background-color:{bg}; color:{fg}; border:1px solid {border}; '
                    f'font-size:8.5pt;">{html.escape(note)}</td></tr></table>'
                )

    return _wrap_document("".join(parts), palette)


def render_message_html(
    title: str,
    message: str,
    palette: UmnSoftPalette,
    *,
    tone: str = "neutral",
    badge_text: str | None = None,
    path: Path | None = None,
) -> str:
    """Render an empty, unreadable, or error state in the UMN Soft summary style."""
    parts: list[str] = []
    badge_html = ""
    if badge_text:
        badge_html = (
            '<table cellspacing="0" cellpadding="0"><tr>'
            + _render_badge_cell(badge_text, tone, palette, css_class=f"badge-status badge-{tone}")
            + "</tr></table>"
        )
    parts.append(
        f'<table width="100%" cellspacing="0" cellpadding="0" '
        f'style="margin-bottom:8px; border-bottom:1px solid {palette.section_border}; padding-bottom:4px;">'
        f'<tr>'
        f'<td valign="middle" style="font-size:9.6pt; font-weight:700; color:{palette.maroon};">'
        f'{html.escape(title)}</td>'
        f'<td align="right" valign="middle">{badge_html}</td>'
        f'</tr></table>'
    )
    if path is not None:
        parts.append(_render_kv_rows([("File", str(path), True)], palette))
    bg, fg, border = _badge_colors(palette, tone)
    if tone in ("rose", "gold"):
        parts.append(
            f'<table width="100%" cellspacing="0" cellpadding="6" style="margin-top:4px;">'
            f'<tr><td style="background-color:{bg}; color:{fg}; border:1px solid {border}; '
            f'font-size:8.6pt;">{html.escape(message)}</td></tr></table>'
        )
    else:
        parts.append(
            f'<div style="color:{palette.text_secondary}; font-size:8.8pt; padding:4px 2px;">'
            f'{html.escape(message)}</div>'
        )
    return _wrap_document("".join(parts), palette)


__all__ = [
    "SECTION_IDS",
    "format_duration_hms",
    "format_eng",
    "format_interval",
    "format_local_datetime",
    "render_message_html",
    "render_session_report_html",
]
