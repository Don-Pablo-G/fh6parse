"""Portrait USB kiosk for Raspberry Pi 5 (Waveshare 1024×600 stood on the short edge → 600×1024): file + mill encoders, three print buttons, optional sleep GPIO, screensaver."""

from __future__ import annotations

import configparser
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
import tkinter as tk
from tkinter import font as tkfont

from . import usbwatch
from ._version import display_version
from .cadmark import (
    apply_file_row,
    clear_file_tree,
    cube_photo,
    insert_file_row,
    make_file_tree,
    row_is_ready,
    step_photo,
)
from .i18n import (
    KIOSK_DEFAULT,
    cad_status_label,
    file_count,
    parse_language,
    t,
    tool_count,
    update_button_label,
    usb_count,
)
from .idle import ScreensaverGate
from .machtime import (
    DEFAULT_MACHINE,
    MachineProfile,
    RAPID_MM_PER_MIN,
    ROTARY_DEG_PER_MIN,
    format_machine_time,
)
from .modelmatch import is_under
from .modelprep import cad_status, ModelPrep
from .parser import ParseResult, parse_nc_file
from .printer import (
    PrinterStatus,
    printer_block_key,
    print_ticket,
    query_printer_status,
)
from .report import (
    GUI_SECTION_KEYS,
    PAPER_80MM,
    PAPER_80MM_LOAD,
    PAPER_80MM_SET,
    PAPER_A4,
    ReportSections,
    SECTIONS_LOAD,
    SECTIONS_RUN,
    SECTIONS_SET,
    format_report,
    normalize_paper,
    parse_report_sections,
    sections_for_paper,
    ticket_image_paths,
)
from .safepath import is_protected
from .update import UpdateCheck, find_git_root, version_key

BG = "#111111"
ACCENT = "#e6b800"
MUTED = "#c8c8c8"
ERR = "#ff6b6b"
OK = "#8fd19e"
BTN_LOAD = "#1f8a3a"
BTN_SET = "#e6b800"
BTN_RUN = "#c41e3a"

BCM_MIN = 0
BCM_MAX = 27
ENCODER_STEPS_MAX = 16
BUTTON_DELAY_MAX = 30.0
BUTTON_DELAY_STEP = 0.5
SCREEN_NATIVE = (600, 1024)
PREVIEW_DEBOUNCE_MS = 180
PREVIEW_CACHE_MAX = 40
FileStamp = tuple[float, int]
PreviewCacheEntry = tuple[FileStamp, str, ParseResult]
UI_OVERLAY_KEYS = (
    "language",
    "encoder_clk",
    "encoder_dt",
    "encoder_swap",
    "encoder_steps",
    "encoder_mill_clk",
    "encoder_mill_dt",
    "encoder_mill_swap",
    "button_run",
    "button_load",
    "button_set",
    "button_spare",
    "button_delay",
    "machine",
    "report_load",
    "report_set",
    "report_run",
)


def file_stamp(path: Path) -> FileStamp | None:
    """mtime + size so a FAT overwrite (2 s mtime) still busts the preview cache."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime, int(st.st_size))


def preview_cache_stale(
    cached: FileStamp | None, disk: FileStamp | None
) -> bool:
    """True when the highlighted NC exists and does not match the cached stamp."""
    if disk is None:
        return False
    return cached != disk


def usb_remove_hint(lang: str, *, has_usb: bool, busy: bool) -> str:
    """Status chip: wait while the stick is being read, else safe to unplug."""
    if not has_usb:
        return ""
    return t(lang, "usb_busy" if busy else "usb_safe")


def path_on_usb(path: Path, mounts: list[Path] | set[Path]) -> bool:
    try:
        target = path.resolve()
    except OSError:
        return False
    for root in mounts:
        try:
            base = Path(root).resolve()
        except OSError:
            continue
        if target == base or is_under(target, base):
            return True
    return False


def next_unused_bcm(current: int, used: set[int], delta: int) -> int:
    """Walk BCM numbers, skipping pins already assigned to another function."""
    span = BCM_MAX - BCM_MIN + 1
    step = 1 if delta >= 0 else -1
    p = current
    for _ in range(span):
        p = BCM_MIN + (p - BCM_MIN + step) % span
        if p not in used:
            return p
    return current


def encoder_file_delta(delta: int, leftover: int, steps: int) -> tuple[int, int]:
    """Map GPIO ticks to files with a stable rest valley.

    ``steps`` is ticks from one detent rest (tooth valley) to the next.
    The highlight changes at half a tooth — e.g. 10° to the next rest,
    ~5° to change the file — so a wiggle at rest does not skip files.
    ``leftover`` is position relative to the current rest (0 = valley).
    """
    n = max(1, int(steps))
    acc = leftover + int(delta)
    if n == 1:
        return acc, 0
    half = n // 2
    moved = 0
    if delta > 0:
        while acc >= half:
            moved += 1
            acc -= n
    elif delta < 0:
        while acc <= -half:
            moved -= 1
            acc += n
    return moved, acc


def mill_list_index(machines: list, machine_id: str) -> int:
    """Index of ``machine_id`` in the mill list. Unknown id stays at 0."""
    ids = [m.id for m in machines]
    try:
        return ids.index(machine_id)
    except ValueError:
        return 0


def wrap_index(index: int, delta: int, count: int) -> int:
    """Step ``index`` by ``delta`` and wrap. Empty list stays at 0."""
    if count <= 0:
        return 0
    return (int(index) + int(delta)) % int(count)


def iso_preview_max(pane_w: int, pane_h: int, preview_h: int) -> tuple[int, int]:
    """Cap the on-screen isometric so it stays inside the 600×1024 preview band."""
    w = max(80, int(pane_w) - 8)
    h = max(64, int(pane_h) - max(0, int(preview_h)) - 12)
    return w, h


def cycle_choice(values: list[str], current: str, delta: int) -> str:
    """Next value in ``values``, wrapping from last to first (and back)."""
    if not values:
        return current
    try:
        i = values.index(current)
    except ValueError:
        i = 0
    return values[wrap_index(i, delta, len(values))]


def print_is_locked(busy: bool, lock_until: float, now: float) -> bool:
    """True while a ticket is printing or the post-print wait has not elapsed."""
    return bool(busy) or now < lock_until


def format_button_delay(seconds: float) -> str:
    return f"{float(seconds):.1f} s"


def wheel_steps(event: tk.Event) -> int:
    """Mouse-wheel / trackpad delta as integer canvas scroll units."""
    num = getattr(event, "num", None)
    if num == 4:
        return -1
    if num == 5:
        return 1
    delta = int(getattr(event, "delta", 0) or 0)
    if not delta:
        return 0
    if abs(delta) >= 120:
        return int(-delta / 120)
    return -1 if delta > 0 else 1


def bind_mousewheel(widget: tk.Misc, handler) -> None:
    widget.bind("<MouseWheel>", handler)
    widget.bind("<Button-4>", handler)
    widget.bind("<Button-5>", handler)


def bind_mousewheel_tree(widget: tk.Misc, handler) -> None:
    bind_mousewheel(widget, handler)
    for child in widget.winfo_children():
        bind_mousewheel_tree(child, handler)


def scroll_canvas(canvas: tk.Canvas, event: tk.Event) -> str:
    steps = wheel_steps(event)
    if steps:
        canvas.yview_scroll(steps, "units")
    return "break"


@dataclass
class KioskConfig:
    width: int = 600
    height: int = 1024
    fullscreen: bool = True
    idle_seconds: float = 60.0
    encoder_clk: int = 17
    encoder_dt: int = 27
    encoder_swap: bool = False
    encoder_steps: int = 1
    encoder_mill_clk: int = 5
    encoder_mill_dt: int = 6
    encoder_mill_swap: bool = False
    button_run: int = 22
    button_load: int = 23
    button_set: int = 24
    button_spare: int = 25
    button_delay: float = 2.0
    printer_queue: str = ""
    printer_device: str = "/dev/usb/lp0"
    usb_poll_ms: int = 500
    scan_depth: int = 1
    extensions: tuple[str, ...] = (".nc", ".tap")
    extra_roots: list[Path] = field(default_factory=list)
    model_roots: list[Path] = field(default_factory=list)
    language: str = ""
    machine_id: str = "default"
    last_nc_dir: str = ""
    last_out_dir: str = ""
    last_paper: str = PAPER_A4
    step_overrides: dict[str, Path] = field(default_factory=dict)
    report_sections: str = ""
    report_load: str = ""
    report_set: str = ""
    report_run: str = ""
    machines: list[MachineProfile] = field(default_factory=lambda: [DEFAULT_MACHINE])
    source: Path | None = None

    def machine_by_id(self, mid: str) -> MachineProfile | None:
        want = _slug_machine_id(mid)
        for mill in self.machines:
            if mill.id == want:
                return mill
        return None

    def active_machine(self) -> MachineProfile:
        return self.machine_by_id(self.machine_id) or self.machines[0]

    def sections_for(self, paper: str | None):
        return sections_for_paper(
            paper,
            load=self.report_load,
            set=self.report_set,
            run=self.report_run,
        )


def _ini_paths(raw: str) -> list[Path]:
    chunks = raw.replace(",", os.pathsep).split(os.pathsep)
    return [Path(p.strip()) for p in chunks if p.strip()]


def default_config_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ.get("FH6PARSE_KIOSK_INI")
    if env:
        paths.append(Path(env))
    paths.append(Path.cwd() / "fh6parse-kiosk.ini")
    if getattr(sys, "frozen", False):
        paths.append(Path(sys.executable).resolve().parent / "fh6parse-kiosk.ini")
    else:
        paths.append(Path(__file__).resolve().parent.parent / "fh6parse-kiosk.ini")
    paths.append(Path("/etc/fh6parse-kiosk.ini"))
    return paths


def kiosk_config_write_path() -> Path:
    """Ini the GUI writes when the operator picks STEP folders."""
    env = os.environ.get("FH6PARSE_KIOSK_INI")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "fh6parse-kiosk.ini"
    return Path.cwd() / "fh6parse-kiosk.ini"


def ui_overlay_path() -> Path:
    """Writable per-user file for language, mill, last folder/paper, and GPIO."""
    return Path.home() / ".config" / "fh6parse" / "ui.ini"


def machine_db_path() -> Path:
    """Mill table outside the git checkout and next-to-exe folder.

    UPDATE (git pull, Windows exe swap) never writes this file. Add mill always
    lands here so a new package cannot replace the shop mill list.
    """
    return Path.home() / ".config" / "fh6parse" / "machines.ini"


def path_is_app_checkout(path: Path) -> bool:
    """True when ``path`` sits in this app's git tree (UPDATE can replace it)."""
    app = find_git_root(Path(__file__))
    here = find_git_root(path)
    if app is None or here is None:
        return False
    try:
        return here.resolve() == app.resolve()
    except OSError:
        return False


def _slug_machine_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower())
    return slug.strip("-.") or "default"


def unique_machine_id(name: str, existing: set[str] | None = None) -> str:
    """Id for a new mill. Never reuses `default` or an id already in the table."""
    taken = set(existing or ())
    taken.add("default")
    base = _slug_machine_id(name)
    if base == "default":
        base = "mill"
    elif base.startswith("default-"):
        rest = base[len("default-") :]
        base = rest or "mill"
    slug = base
    n = 2
    while slug in taken:
        slug = f"{base}-{n}"
        n += 1
    return slug


def _parse_form_number(raw: str, default: float) -> float:
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return default
    return float(text)


def _parse_optional_float(raw: str) -> float | None:
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return None
    return float(text)


def parse_machine_form(
    *,
    name: str,
    rapid_m_min: str = "",
    rotary_deg_min: str = "",
    tool_change_s: str = "",
    tool_length_mm: str = "",
    atc_x: str = "",
    atc_y: str = "",
    atc_z: str = "",
    offset_x: str = "",
    offset_y: str = "",
    offset_z: str = "",
    x_min: str = "",
    x_max: str = "",
    y_min: str = "",
    y_max: str = "",
    z_min: str = "",
    z_max: str = "",
    mrzp_x: str = "",
    mrzp_y: str = "",
    mrzp_z: str = "",
    max_rpm: str = "",
    existing_ids: set[str] | None = None,
) -> MachineProfile:
    """Build a MachineProfile from the Add mill form. Raises ValueError(i18n key)."""
    label = " ".join((name or "").split())
    if not label:
        raise ValueError("machine_name_required")
    try:
        rapid_m = _parse_form_number(rapid_m_min, RAPID_MM_PER_MIN / 1000.0)
        rotary = _parse_form_number(rotary_deg_min, ROTARY_DEG_PER_MIN)
        tchg = _parse_form_number(tool_change_s, 0.0)
        tlen = _parse_form_number(tool_length_mm, 0.0)
        ax = _parse_optional_float(atc_x)
        ay = _parse_optional_float(atc_y)
        az = _parse_optional_float(atc_z)
        ox = _parse_optional_float(offset_x)
        oy = _parse_optional_float(offset_y)
        oz = _parse_optional_float(offset_z)
        xmin = _parse_optional_float(x_min)
        xmax = _parse_optional_float(x_max)
        ymin = _parse_optional_float(y_min)
        ymax = _parse_optional_float(y_max)
        zmin = _parse_optional_float(z_min)
        zmax = _parse_optional_float(z_max)
        mx = _parse_optional_float(mrzp_x)
        my = _parse_optional_float(mrzp_y)
        mz = _parse_optional_float(mrzp_z)
        rpm = _parse_optional_float(max_rpm)
    except ValueError as exc:
        raise ValueError("machine_bad_number") from exc
    if rapid_m <= 0 or rotary <= 0 or tchg < 0 or tlen < 0:
        raise ValueError("machine_bad_number")
    if rpm is not None and rpm <= 0:
        raise ValueError("machine_bad_number")
    return MachineProfile(
        id=unique_machine_id(label, existing_ids),
        name=label,
        rapid_mm_min=rapid_m * 1000.0,
        rotary_deg_min=rotary,
        tool_change_s=tchg,
        atc_x=ax,
        atc_y=ay,
        atc_z=az,
        offset_x=ox,
        offset_y=oy,
        offset_z=oz,
        tool_length_mm=tlen,
        x_min=xmin,
        x_max=xmax,
        y_min=ymin,
        y_max=ymax,
        z_min=zmin,
        z_max=zmax,
        mrzp_x=mx,
        mrzp_y=my,
        mrzp_z=mz,
        max_rpm=rpm,
    )


MILL_FORM_SCALARS = (
    ("machine_name", ""),
    ("machine_rapid", "20"),
    ("machine_rotary", "5400"),
    ("machine_tchg", "0"),
    ("machine_max_rpm", ""),
    ("machine_tool_len", ""),
)
MILL_FORM_ATC = ("machine_atc_x", "machine_atc_y", "machine_atc_z")
MILL_FORM_OFFSET = ("machine_offset_x", "machine_offset_y", "machine_offset_z")
MILL_FORM_MRZP = ("machine_mrzp_x", "machine_mrzp_y", "machine_mrzp_z")
MILL_FORM_TRAVEL = (
    ("machine_x_min", "machine_x_max"),
    ("machine_y_min", "machine_y_max"),
    ("machine_z_min", "machine_z_max"),
)
MILL_FORM_FIELDS = (
    *MILL_FORM_SCALARS,
    *[(key, "") for key in MILL_FORM_ATC],
    *[(key, "") for key in MILL_FORM_OFFSET],
    *[(key, "") for pair in MILL_FORM_TRAVEL for key in pair],
)


def mill_from_form_entries(
    entries: dict, existing_ids: set[str] | None = None
) -> MachineProfile:
    return parse_machine_form(
        name=entries["machine_name"].get(),
        rapid_m_min=entries["machine_rapid"].get(),
        rotary_deg_min=entries["machine_rotary"].get(),
        tool_change_s=entries["machine_tchg"].get(),
        tool_length_mm=entries["machine_tool_len"].get(),
        atc_x=entries["machine_atc_x"].get(),
        atc_y=entries["machine_atc_y"].get(),
        atc_z=entries["machine_atc_z"].get(),
        offset_x=entries["machine_offset_x"].get(),
        offset_y=entries["machine_offset_y"].get(),
        offset_z=entries["machine_offset_z"].get(),
        x_min=entries["machine_x_min"].get(),
        x_max=entries["machine_x_max"].get(),
        y_min=entries["machine_y_min"].get(),
        y_max=entries["machine_y_max"].get(),
        z_min=entries["machine_z_min"].get(),
        z_max=entries["machine_z_max"].get(),
        mrzp_x=entries["machine_mrzp_x"].get() if "machine_mrzp_x" in entries else "",
        mrzp_y=entries["machine_mrzp_y"].get() if "machine_mrzp_y" in entries else "",
        mrzp_z=entries["machine_mrzp_z"].get() if "machine_mrzp_z" in entries else "",
        max_rpm=entries["machine_max_rpm"].get(),
        existing_ids=existing_ids,
    )


def machine_display_name(mill: MachineProfile, lang: str) -> str:
    """Translate the built-in mill; keep operator-chosen names as typed."""
    if mill.id == "default" and mill.name == DEFAULT_MACHINE.name:
        return t(lang, "machine_default")
    return mill.name


def _ini_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:g}"


def _opt_ini_float(src: configparser.SectionProxy, key: str) -> float | None:
    raw = src.get(key, fallback="").strip().replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _positive_opt_rpm(src: configparser.SectionProxy) -> float | None:
    value = _opt_ini_float(src, "max_rpm")
    if value is None or value <= 0:
        return None
    return value


def _opt_ini_float_any(src: configparser.SectionProxy, *keys: str) -> float | None:
    for key in keys:
        value = _opt_ini_float(src, key)
        if value is not None:
            return value
    return None


def _machine_from_section(
    section: str, src: configparser.SectionProxy
) -> MachineProfile | None:
    rest = section.split(".", 1)[1].strip() if "." in section else ""
    mid = _slug_machine_id(rest)
    if not rest:
        return None
    name = src.get("name", fallback=mid).strip() or mid
    rapid = src.getfloat("rapid_mm_min", fallback=RAPID_MM_PER_MIN)
    if rapid <= 0:
        rapid = RAPID_MM_PER_MIN
    rotary = src.getfloat("rotary_deg_min", fallback=ROTARY_DEG_PER_MIN)
    if rotary <= 0:
        rotary = ROTARY_DEG_PER_MIN
    tchg = src.getfloat("tool_change_s", fallback=0.0)
    if tchg < 0:
        tchg = 0.0
    tlen = src.getfloat("tool_length_mm", fallback=0.0)
    if tlen < 0:
        tlen = 0.0
    return MachineProfile(
        id=mid,
        name=name,
        rapid_mm_min=rapid,
        rotary_deg_min=rotary,
        tool_change_s=tchg,
        atc_x=_opt_ini_float(src, "atc_x"),
        atc_y=_opt_ini_float(src, "atc_y"),
        atc_z=_opt_ini_float(src, "atc_z"),
        atc_b=_opt_ini_float(src, "atc_b"),
        atc_c=_opt_ini_float(src, "atc_c"),
        offset_x=_opt_ini_float_any(src, "offset_x", "g54_x"),
        offset_y=_opt_ini_float_any(src, "offset_y", "g54_y"),
        offset_z=_opt_ini_float_any(src, "offset_z", "g54_z"),
        offset_b=_opt_ini_float_any(src, "offset_b", "g54_b"),
        offset_c=_opt_ini_float_any(src, "offset_c", "g54_c"),
        tool_length_mm=tlen,
        x_min=_opt_ini_float(src, "x_min"),
        x_max=_opt_ini_float(src, "x_max"),
        y_min=_opt_ini_float(src, "y_min"),
        y_max=_opt_ini_float(src, "y_max"),
        z_min=_opt_ini_float(src, "z_min"),
        z_max=_opt_ini_float(src, "z_max"),
        mrzp_x=_opt_ini_float(src, "mrzp_x"),
        mrzp_y=_opt_ini_float(src, "mrzp_y"),
        mrzp_z=_opt_ini_float(src, "mrzp_z"),
        max_rpm=_positive_opt_rpm(src),
    )


def merge_machines(
    parsers: list[configparser.ConfigParser], selected: str = ""
) -> tuple[str, list[MachineProfile]]:
    """Built-in default plus every [machine.<id>] section (later files win)."""
    by_id: dict[str, MachineProfile] = {"default": DEFAULT_MACHINE}
    for parser in parsers:
        for section in parser.sections():
            if not section.lower().startswith("machine."):
                continue
            mill = _machine_from_section(section, parser[section])
            if mill is not None:
                by_id[mill.id] = mill
    machines = [by_id.pop("default")]
    machines.extend(sorted(by_id.values(), key=lambda m: (m.name.lower(), m.id)))
    sel = _slug_machine_id(selected) if selected.strip() else "default"
    if sel not in {m.id for m in machines}:
        sel = "default"
    return sel, machines


def format_kiosk_preview(
    result: ParseResult,
    *,
    lang: str,
    step_ready: bool = False,
    cad_reason: str | None = None,
) -> str:
    """One screen block: each op's tool count and cycle, then why 3D is missing."""
    lines: list[str] = []
    ops = result.operations or []
    if not ops:
        lines.append(t(lang, "preview_no_tools"))
    for op in ops:
        seconds = sum(u.time_s for u in op.usages)
        incomplete = any(u.time_incomplete for u in op.usages)
        time = format_machine_time(seconds, incomplete=incomplete)
        lines.append(f"{op.title}  {tool_count(lang, len(op.summaries))}  {time}")
    reason = cad_reason or ("ready" if step_ready else "no_step")
    lines.append(cad_status_label(lang, reason))
    return "\n".join(lines)


def save_kiosk_values(
    updates: dict[str, str],
    dest: Path | None = None,
    *,
    source: Path | None = None,
) -> Path:
    """Merge keys into [kiosk] without dropping the rest of the ini.

    Always read ``dest`` first when it exists so ``[machine.*]`` (and other
    extra sections) on that file are not replaced by a thinner ``source``.
    """
    path = dest or source or kiosk_config_write_path()
    parser = configparser.ConfigParser()
    if path.is_file():
        parser.read(path, encoding="utf-8")
    elif source is not None and source.is_file():
        parser.read(source, encoding="utf-8")
    if not parser.has_section("kiosk"):
        parser.add_section("kiosk")
    for key, value in updates.items():
        parser.set("kiosk", key, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        parser.write(fh)
    return path


def save_model_roots(roots: list[Path], dest: Path | None = None) -> Path:
    return save_kiosk_values(
        {"model_roots": ",".join(str(p) for p in roots)}, dest
    )


def format_step_overrides(mapping: dict[str, Path] | dict[str, str] | None) -> str:
    """JSON list of [nc, stp] pairs. %% so ConfigParser interpolation stays quiet."""
    rows: list[list[str]] = []
    for nc, stp in (mapping or {}).items():
        key = str(nc).strip()
        value = str(stp).strip()
        if key and value:
            rows.append([key, value])
    return json.dumps(rows, ensure_ascii=True).replace("%", "%%")


def parse_step_overrides(raw: str | None) -> dict[str, Path]:
    text = (raw or "").strip()
    if not text:
        return {}
    text = text.replace("%%", "%")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    out: dict[str, Path] = {}
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        nc = str(item[0]).strip()
        stp = str(item[1]).strip()
        if nc and stp:
            out[nc] = Path(stp)
    return out


def save_step_overrides(
    mapping: dict[str, Path] | dict[str, str],
    dest: Path | None = None,
    *,
    source: Path | None = None,
) -> Path:
    return save_kiosk_values(
        {"step_overrides": format_step_overrides(mapping)},
        dest,
        source=source,
    )


def save_machine_profile(
    mill: MachineProfile,
    dest: Path | None = None,
    *,
    source: Path | None = None,
    select: bool = True,
) -> Path:
    """Write [machine.<id>] (and kiosk.machine) without dropping other sections."""
    path = dest or source or kiosk_config_write_path()
    parser = configparser.ConfigParser()
    if path.is_file():
        parser.read(path, encoding="utf-8")
    elif source is not None and source.is_file():
        parser.read(source, encoding="utf-8")
    section = f"machine.{mill.id}"
    if not parser.has_section(section):
        parser.add_section(section)
    parser.set(section, "name", mill.name)
    parser.set(section, "rapid_mm_min", _ini_number(mill.rapid_mm_min))
    parser.set(section, "rotary_deg_min", _ini_number(mill.rotary_deg_min))
    parser.set(section, "tool_change_s", _ini_number(mill.tool_change_s))
    coords = (
        ("atc_x", mill.atc_x),
        ("atc_y", mill.atc_y),
        ("atc_z", mill.atc_z),
        ("atc_b", mill.atc_b),
        ("atc_c", mill.atc_c),
        ("offset_x", mill.offset_x),
        ("offset_y", mill.offset_y),
        ("offset_z", mill.offset_z),
        ("offset_b", mill.offset_b),
        ("offset_c", mill.offset_c),
        ("x_min", mill.x_min),
        ("x_max", mill.x_max),
        ("y_min", mill.y_min),
        ("y_max", mill.y_max),
        ("z_min", mill.z_min),
        ("z_max", mill.z_max),
        ("mrzp_x", mill.mrzp_x),
        ("mrzp_y", mill.mrzp_y),
        ("mrzp_z", mill.mrzp_z),
    )
    for key, value in coords:
        if value is None:
            if parser.has_option(section, key):
                parser.remove_option(section, key)
        else:
            parser.set(section, key, _ini_number(value))
    for legacy in ("g54_x", "g54_y", "g54_z", "g54_b", "g54_c"):
        if parser.has_option(section, legacy):
            parser.remove_option(section, legacy)
    if mill.tool_length_mm:
        parser.set(section, "tool_length_mm", _ini_number(mill.tool_length_mm))
    elif parser.has_option(section, "tool_length_mm"):
        parser.remove_option(section, "tool_length_mm")
    if mill.max_rpm:
        parser.set(section, "max_rpm", _ini_number(mill.max_rpm))
    elif parser.has_option(section, "max_rpm"):
        parser.remove_option(section, "max_rpm")
    if select:
        if not parser.has_section("kiosk"):
            parser.add_section("kiosk")
        parser.set("kiosk", "machine", mill.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        parser.write(fh)
    return path


def persist_machine_profile(
    mill: MachineProfile,
    extra: Path | None = None,
) -> Path:
    """Write the mill into the user mill database. Never into the git checkout.

    Also mirrors into ``ui.ini`` (older overlays) and into ``extra`` when that
    file is outside this repo (``/etc`` on the Pi, next to a frozen exe).
    """
    saved = save_machine_profile(mill, dest=machine_db_path())
    try:
        save_machine_profile(mill, dest=ui_overlay_path())
    except OSError:
        pass
    if extra is None:
        return saved
    if path_is_app_checkout(extra):
        return saved
    try:
        save_machine_profile(
            mill,
            dest=extra,
            source=extra if extra.is_file() else None,
        )
    except OSError:
        pass
    return saved


def parse_gui_paper(raw: str) -> str:
    paper = (raw or "").strip().lower().replace(" ", "")
    if paper in {PAPER_80MM, "80", "80mmthermal", "thermal"}:
        return PAPER_80MM
    return PAPER_A4


def _apply_gui_memory(cfg: KioskConfig, src: configparser.SectionProxy) -> None:
    nc = src.get("last_nc_dir", fallback="").strip()
    if nc:
        cfg.last_nc_dir = nc
    out = src.get("last_out_dir", fallback="").strip()
    if out:
        cfg.last_out_dir = out
    paper = src.get("last_paper", fallback="").strip()
    if paper:
        cfg.last_paper = parse_gui_paper(paper)
    sections = src.get("report_sections", fallback="").strip()
    if sections:
        cfg.report_sections = parse_report_sections(sections).to_csv()
    for key in ("report_load", "report_set", "report_run"):
        raw = src.get(key, fallback="").strip()
        if raw:
            setattr(cfg, key, parse_report_sections(raw).to_csv())
    try:
        over_raw = src.get("step_overrides", fallback="", raw=True)
    except (configparser.InterpolationError, ValueError):
        over_raw = ""
    parsed = parse_step_overrides(over_raw)
    if parsed:
        cfg.step_overrides = parsed


def _clamp_bcm(value: int) -> int:
    return max(BCM_MIN, min(BCM_MAX, int(value)))


def _clamp_encoder_steps(value: int) -> int:
    return max(1, min(ENCODER_STEPS_MAX, int(value)))


def _clamp_button_delay(value: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 2.0
    if v != v:
        return 2.0
    return max(0.0, min(BUTTON_DELAY_MAX, round(v, 1)))


def _ini_bcm(src: configparser.SectionProxy, *keys: str, default: int) -> int:
    for key in keys:
        if key in src:
            return _clamp_bcm(src.getint(key, fallback=default))
    return default


def _apply_gpio_section(cfg: KioskConfig, src: configparser.SectionProxy) -> None:
    if "encoder_clk" in src:
        cfg.encoder_clk = _clamp_bcm(src.getint("encoder_clk", fallback=cfg.encoder_clk))
    if "encoder_dt" in src:
        cfg.encoder_dt = _clamp_bcm(src.getint("encoder_dt", fallback=cfg.encoder_dt))
    if "encoder_swap" in src:
        cfg.encoder_swap = src.getboolean("encoder_swap", fallback=cfg.encoder_swap)
    if "encoder_steps" in src:
        cfg.encoder_steps = _clamp_encoder_steps(
            src.getint("encoder_steps", fallback=cfg.encoder_steps)
        )
    if "encoder_mill_clk" in src:
        cfg.encoder_mill_clk = _clamp_bcm(
            src.getint("encoder_mill_clk", fallback=cfg.encoder_mill_clk)
        )
    if "encoder_mill_dt" in src:
        cfg.encoder_mill_dt = _clamp_bcm(
            src.getint("encoder_mill_dt", fallback=cfg.encoder_mill_dt)
        )
    if "encoder_mill_swap" in src:
        cfg.encoder_mill_swap = src.getboolean(
            "encoder_mill_swap", fallback=cfg.encoder_mill_swap
        )
    if "button_delay" in src:
        cfg.button_delay = _clamp_button_delay(
            src.getfloat("button_delay", fallback=cfg.button_delay)
        )
    cfg.button_run = _ini_bcm(
        src, "button_run", "button_full", default=cfg.button_run
    )
    cfg.button_load = _ini_bcm(
        src, "button_load", "button_min", default=cfg.button_load
    )
    if "button_set" in src:
        cfg.button_set = _clamp_bcm(src.getint("button_set", fallback=cfg.button_set))
    if "button_spare" in src:
        cfg.button_spare = _clamp_bcm(
            src.getint("button_spare", fallback=cfg.button_spare)
        )


def load_kiosk_config(explicit: Path | None = None) -> KioskConfig:
    cfg = KioskConfig()
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"kiosk config not found: {explicit}")
        chosen = explicit
    else:
        chosen = next((p for p in default_config_paths() if p.is_file()), None)
    parsers: list[configparser.ConfigParser] = []
    machine_id = ""
    if chosen is not None:
        cfg.source = chosen
        parser = configparser.ConfigParser()
        parser.read(chosen, encoding="utf-8")
        parsers.append(parser)
        if parser.has_section("kiosk"):
            src = parser["kiosk"]
            cfg.fullscreen = src.getboolean("fullscreen", fallback=cfg.fullscreen)
            cfg.idle_seconds = src.getfloat("idle_seconds", fallback=cfg.idle_seconds)
            _apply_gpio_section(cfg, src)
            cfg.printer_queue = src.get("printer_queue", fallback=cfg.printer_queue).strip()
            cfg.printer_device = src.get("printer_device", fallback=cfg.printer_device)
            cfg.usb_poll_ms = src.getint("usb_poll_ms", fallback=cfg.usb_poll_ms)
            cfg.scan_depth = src.getint("scan_depth", fallback=cfg.scan_depth)
            ext_raw = src.get("extensions", fallback=",".join(cfg.extensions))
            cfg.extensions = tuple(
                e.strip() if e.strip().startswith(".") else f".{e.strip()}"
                for e in ext_raw.split(",")
                if e.strip()
            )
            extra = src.get("extra_roots", fallback="")
            cfg.extra_roots = _ini_paths(extra)
            models = src.get("model_roots", fallback="")
            cfg.model_roots = _ini_paths(models)
            lang_raw = src.get("language", fallback="").strip()
            cfg.language = (
                parse_language(lang_raw, default=KIOSK_DEFAULT) if lang_raw else ""
            )
            machine_id = src.get("machine", fallback="").strip()
            _apply_gui_memory(cfg, src)
    overlay = ui_overlay_path()
    if overlay.is_file():
        extra = configparser.ConfigParser()
        extra.read(overlay, encoding="utf-8")
        parsers.append(extra)
        if extra.has_section("kiosk"):
            over_sec = extra["kiosk"]
            over = over_sec.get("language", "").strip()
            if over:
                cfg.language = parse_language(over, default=KIOSK_DEFAULT)
            _apply_gpio_section(cfg, over_sec)
            over_m = over_sec.get("machine", "").strip()
            if over_m:
                machine_id = over_m
            _apply_gui_memory(cfg, over_sec)
    mill_db = machine_db_path()
    if mill_db.is_file():
        db = configparser.ConfigParser()
        db.read(mill_db, encoding="utf-8")
        parsers.append(db)
        if db.has_section("kiosk"):
            over_m = db["kiosk"].get("machine", "").strip()
            if over_m:
                machine_id = over_m
    cfg.machine_id, cfg.machines = merge_machines(parsers, machine_id)
    cfg.width, cfg.height = SCREEN_NATIVE
    return cfg


def prefer_lgpio_factory() -> str:
    """Use lgpio when present (Pi 5 RP1). RPi.GPIO does not work on Pi 5.

    Honours GPIOZERO_PIN_FACTORY if already set. Returns the factory name, or
    an empty string when gpiozero should keep its default (Pi 3/4, or PC).
    """
    existing = os.environ.get("GPIOZERO_PIN_FACTORY", "").strip()
    if existing:
        return existing
    try:
        from gpiozero import Device
        from gpiozero.pins.lgpio import LGPIOFactory
    except ImportError:
        return ""
    try:
        Device.pin_factory = LGPIOFactory()
    except Exception:
        return ""
    return "lgpio"


def _gpio_fail_hint(exc: BaseException, lang: str = KIOSK_DEFAULT) -> str:
    text = str(exc)
    lowered = text.lower()
    if (
        "rpigpio" in lowered
        or "rpi.gpio" in lowered
        or "pin factory" in lowered
        or "lgpio" in lowered
    ):
        return f"{text}  ({t(lang, 'gpio_pi5')})"
    return text


def _dpms(force: str) -> None:
    """Blank or wake the panel via xset when running under X11."""
    try:
        subprocess.run(
            ["xset", "+dpms"],
            check=False,
            capture_output=True,
            timeout=2,
        )
        subprocess.run(
            ["xset", "dpms", "force", force],
            check=False,
            capture_output=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


class KioskApp(tk.Tk):
    def __init__(self, cfg: KioskConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.gate = ScreensaverGate(cfg.idle_seconds)
        self._files: list[Path] = []
        self._mounts: set[Path] = set()
        self._index = 0
        self._idle_job: str | None = None
        self._poll_job: str | None = None
        self._gpio: list[object] = []
        self._status_job: str | None = None
        self._bound_all: list[str] = []
        self._models = ModelPrep(cfg.model_roots)
        self._update_available = False
        self._updating = False
        self._update_check_inflight = False
        self._pending_update: UpdateCheck | None = None
        self._lang = parse_language(cfg.language, default=KIOSK_DEFAULT)
        self._config_open = False
        self._config_page = "home"
        self._mill_open = False
        self._enc_leftover = 0
        self._mill_leftover = 0
        self._preview_job: str | None = None
        self._preview_gen = 0
        self._preview_cache: dict[str, PreviewCacheEntry] = {}
        self._preview_inflight = 0
        self._preview_busy_key: str | None = None
        self._preview_busy_stamp: FileStamp | None = None
        self._preview_scheduled_stamp: FileStamp | None = None
        self._print_busy = False
        self._print_lock_until = 0.0
        self._printer_job: str | None = None
        self._printer_key: str | None = None
        self._iso_photo = None
        self._iso_path: Path | None = None
        self._iso_fit_job: str | None = None

        self.title(t(self._lang, "app_title_kiosk", version=display_version()))
        self.configure(bg=BG)
        self.geometry(f"{SCREEN_NATIVE[0]}x{SCREEN_NATIVE[1]}")
        self.minsize(*SCREEN_NATIVE)
        if cfg.fullscreen:
            self.attributes("-fullscreen", True)
        self.bind("<Escape>", self._on_escape)
        self.bind("<Map>", lambda _e: self._claim_input())

        self._build()
        self._bind_keys()
        self._setup_gpio()
        self._poll_usb()
        self._arm_idle()
        self.after(200, self._claim_input)
        self.after(400, self._start_update_check)
        self.after(1500, self._poll_printer)

    def _build(self) -> None:
        family = "DejaVu Sans" if sys.platform.startswith("linux") else "Segoe UI"
        title_font = tkfont.Font(family=family, size=20, weight="bold")
        list_font = tkfont.Font(family=family, size=18, weight="bold")
        small = tkfont.Font(family=family, size=12)
        settings_font = tkfont.Font(family=family, size=12)
        update_font = tkfont.Font(family=family, size=16, weight="bold")
        legend_font = tkfont.Font(family=family, size=12, weight="bold")
        self._font_title = title_font
        self._font_small = small
        self._font_update = update_font
        self._font_legend = legend_font
        wrap = max(200, SCREEN_NATIVE[0] - 24)

        head = tk.Frame(self, bg=BG)
        head.pack(fill=tk.X, padx=10, pady=(8, 2))
        title_row = tk.Frame(head, bg=BG)
        title_row.pack(fill=tk.X)
        self.brand_lbl = tk.Label(
            title_row, text=t(self._lang, "brand"), font=title_font, bg=BG, fg=ACCENT
        )
        self.brand_lbl.pack(side=tk.LEFT)
        self.lang_chip = tk.Label(
            title_row,
            text=t(self._lang, "lang_chip"),
            font=small,
            bg="#2a2a2a",
            fg=ACCENT,
            padx=6,
            pady=1,
            cursor="hand2",
        )
        self.lang_chip.pack(side=tk.RIGHT, pady=(2, 0))
        self.lang_chip.bind("<Button-1>", self._on_config_pointer)
        meta_row = tk.Frame(head, bg=BG)
        meta_row.pack(fill=tk.X, pady=(4, 0))
        self.mill_chip = tk.Label(
            meta_row,
            text=machine_display_name(self.cfg.active_machine(), self._lang),
            font=small,
            bg="#2a2a2a",
            fg=ACCENT,
            padx=6,
            pady=1,
            wraplength=max(160, wrap - 180),
            justify="left",
            anchor="w",
        )
        self.mill_chip.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.version_lbl = tk.Label(
            meta_row,
            text=f"v{display_version()}",
            font=small,
            bg=BG,
            fg=MUTED,
        )
        self.version_lbl.pack(side=tk.RIGHT, padx=(8, 0))
        self.hint = tk.Label(
            head,
            text=t(self._lang, "insert_usb"),
            font=small,
            bg=BG,
            fg=MUTED,
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        self.hint.pack(fill=tk.X, pady=(4, 0))
        self._cad_ready, self._cad_empty = cube_photo(self, size=24, dark=True)
        self._cad_legend, _unused_empty = cube_photo(self, size=20, dark=True)
        legend = tk.Frame(head, bg=BG)
        legend.pack(fill=tk.X, pady=(2, 0))
        tk.Label(legend, image=self._cad_legend, bg=BG).pack(side=tk.LEFT)
        self.cad_legend_lbl = tk.Label(
            legend,
            text=f"  {t(self._lang, 'cad_legend')}",
            font=small,
            bg=BG,
            fg=MUTED,
            wraplength=max(160, wrap - 36),
            justify="left",
            anchor="w",
        )
        self.cad_legend_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        mill_font = tkfont.Font(family=family, size=16, weight="bold")
        mid = tk.Frame(self, bg=BG)
        mid.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(0, weight=3)
        mid.rowconfigure(1, weight=1)
        mid.rowconfigure(2, weight=2)
        self.listbox = make_file_tree(mid, dark=True, font=list_font, rowheight=36)
        self.listbox.column("#0", stretch=True, minwidth=1, width=1)
        self.listbox.grid(row=0, column=0, sticky="nsew", pady=(0, 4))
        self.listbox.bind("<Button-1>", self._on_list_click)
        self.listbox.bind("<MouseWheel>", self._on_wheel)
        self.listbox.bind("<Button-4>", lambda e: self._on_wheel_button(-1))
        self.listbox.bind("<Button-5>", lambda e: self._on_wheel_button(1))
        mill_block = tk.Frame(mid, bg=BG)
        mill_block.grid(row=1, column=0, sticky="nsew", pady=(0, 4))
        mill_block.columnconfigure(0, weight=1)
        mill_block.rowconfigure(1, weight=1)
        self._mill_list_lbl = tk.Label(
            mill_block,
            text=t(self._lang, "machine"),
            font=small,
            bg=BG,
            fg=MUTED,
            anchor="w",
        )
        self._mill_list_lbl.grid(row=0, column=0, sticky="ew")
        self.mill_list = make_file_tree(
            mill_block,
            dark=True,
            font=mill_font,
            rowheight=32,
            style_name="KioskMill.Treeview",
        )
        self.mill_list.column("#0", stretch=True, minwidth=1, width=1)
        self.mill_list.grid(row=1, column=0, sticky="nsew")
        self.mill_list.bind("<Button-1>", self._on_mill_list_click)
        self.mill_list.bind("<MouseWheel>", self._on_mill_wheel)
        self.mill_list.bind("<Button-4>", lambda e: self._on_mill_wheel_button(-1))
        self.mill_list.bind("<Button-5>", lambda e: self._on_mill_wheel_button(1))
        self._preview_pane = tk.Frame(mid, bg=BG)
        self._preview_pane.grid(row=2, column=0, sticky="nsew")
        self._preview_pane.bind("<Configure>", self._on_preview_pane_configure)
        preview_font = tkfont.Font(family=family, size=14, weight="bold")
        self.preview = tk.Label(
            self._preview_pane,
            text="",
            font=preview_font,
            bg=BG,
            fg=ACCENT,
            wraplength=wrap,
            justify="left",
            anchor="nw",
        )
        self.preview.pack(fill=tk.X, anchor="n")
        self.iso_label = tk.Label(
            self._preview_pane,
            bg=BG,
            bd=0,
            highlightthickness=0,
            anchor="nw",
        )

        foot = tk.Frame(self, bg=BG)
        self._foot = foot
        foot.pack(fill=tk.X, padx=10, pady=(2, 8))
        self.update_btn = tk.Button(
            foot,
            text=t(self._lang, "update"),
            font=update_font,
            bg=ACCENT,
            fg="#111111",
            activebackground="#ffd54a",
            activeforeground="#111111",
            disabledforeground="#555555",
            relief="flat",
            bd=0,
            highlightthickness=0,
            height=1,
            wraplength=wrap,
            cursor="hand2",
            command=self._on_update,
        )
        self._keys_hint = tk.Label(
            foot,
            text=t(self._lang, "keys_hint"),
            font=small,
            bg=BG,
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._keys_hint.pack(anchor="w")
        self.status = tk.Label(
            foot,
            text="",
            font=small,
            bg=BG,
            fg=OK,
            wraplength=wrap,
            justify="left",
        )
        self.status.pack(anchor="w", pady=(2, 0))
        self._build_print_legend(legend_font)

        self._build_config_panel(settings_font, update_font)
        self._build_mill_form(settings_font, update_font)
        self._refresh_mill_list()

        self.saver = tk.Frame(self, bg="#000000", takefocus=True, cursor="arrow")
        self.saver.bind("<Button-1>", self._on_saver_pointer)
        self.saver.bind("<Button-2>", self._on_saver_pointer)
        self.saver.bind("<Button-3>", self._on_saver_pointer)
        self.saver.bind("<MouseWheel>", self._on_wheel)
        self.saver.bind("<Button-4>", lambda e: self._on_wheel_button(-1))
        self.saver.bind("<Button-5>", lambda e: self._on_wheel_button(1))

    def _build_print_legend(self, legend_font) -> None:
        """Three colour chips at the screen bottom, left→right with the panel buttons."""
        row = tk.Frame(self._foot, bg=BG)
        self._print_legend = row
        specs = (
            ("_legend_load", BTN_LOAD, "#ffffff", "legend_load"),
            ("_legend_set", BTN_SET, "#111111", "legend_set"),
            ("_legend_run", BTN_RUN, "#ffffff", "legend_run"),
        )
        for i, (attr, bg, fg, key) in enumerate(specs):
            cell = tk.Frame(row, bg=bg)
            cell.pack(
                side=tk.LEFT,
                expand=True,
                fill=tk.BOTH,
                padx=(0 if i == 0 else 6, 0),
            )
            lbl = tk.Label(
                cell,
                text=t(self._lang, key),
                font=legend_font,
                bg=bg,
                fg=fg,
                pady=4,
                justify="center",
            )
            lbl.pack(fill=tk.BOTH, expand=True)
            setattr(self, attr, lbl)
        row.pack(fill=tk.X, pady=(6, 0))

    def _settings_wrap(self, extra: int = 40) -> int:
        return max(160, int(self.cfg.width) - extra)

    def _make_scroll_body(self, parent: tk.Frame):
        body = tk.Frame(parent, bg="#1a1a1a")
        canvas = tk.Canvas(body, bg="#1a1a1a", highlightthickness=0, bd=0)
        scroll = tk.Scrollbar(body, command=canvas.yview, width=16)
        inner = tk.Frame(canvas, bg="#1a1a1a")
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _inner_cfg(_event=None) -> None:
            bbox = canvas.bbox("all")
            if bbox is not None:
                canvas.configure(scrollregion=bbox)

        def _canvas_cfg(event) -> None:
            canvas.itemconfigure(win, width=max(1, event.width))

        inner.bind("<Configure>", _inner_cfg)
        canvas.bind("<Configure>", _canvas_cfg)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        handler = lambda e, c=canvas: scroll_canvas(c, e)
        bind_mousewheel(canvas, handler)
        bind_mousewheel(inner, handler)
        return body, canvas, inner, handler

    def _build_config_panel(self, small, update_font) -> None:
        panel = tk.Frame(
            self,
            bg="#1a1a1a",
            highlightbackground=ACCENT,
            highlightthickness=2,
            padx=6,
            pady=6,
        )
        self._config = panel
        head = tk.Frame(panel, bg="#1a1a1a")
        head.pack(fill=tk.X, padx=4, pady=(4, 0))
        self._config_title = tk.Label(
            head,
            text=t(self._lang, "settings"),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
        )
        self._config_title.pack(side=tk.LEFT, anchor="w")
        self._btn_config_back = tk.Button(
            head,
            text=t(self._lang, "settings_back"),
            font=small,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._show_config_page("home"),
        )

        body, canvas, inner, handler = self._make_scroll_body(panel)
        self._config_canvas = canvas
        self._config_inner = inner
        self._bind_config_wheel = handler
        body.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        wrap = self._settings_wrap()
        self._config_pages: dict[str, tk.Frame] = {}
        home = tk.Frame(inner, bg="#1a1a1a")
        reports = tk.Frame(inner, bg="#1a1a1a")
        gpio = tk.Frame(inner, bg="#1a1a1a")
        knobs = tk.Frame(inner, bg="#1a1a1a")
        self._config_pages = {
            "home": home,
            "reports": reports,
            "gpio": gpio,
            "knobs": knobs,
        }

        self._config_blurb = tk.Label(
            home,
            text=t(self._lang, "settings_blurb"),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._config_blurb.pack(anchor="w", pady=(0, 10))
        self._config_lang_lbl = tk.Label(
            home,
            text=t(self._lang, "language"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_lang_lbl.pack(anchor="w", pady=(0, 8))
        row = tk.Frame(home, bg="#1a1a1a")
        row.pack(fill=tk.X, pady=(0, 12))
        self._btn_pl = tk.Button(
            row,
            text=t(self._lang, "lang_pl"),
            font=update_font,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_language("pl"),
        )
        self._btn_pl.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6), ipady=8)
        self._btn_en = tk.Button(
            row,
            text=t(self._lang, "lang_en"),
            font=update_font,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_language("en"),
        )
        self._btn_en.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0), ipady=8)

        self._config_machine_lbl = tk.Label(
            home,
            text=t(self._lang, "machine"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_machine_lbl.pack(anchor="w", pady=(12, 0))
        mill_row = tk.Frame(home, bg="#1a1a1a")
        mill_row.pack(fill=tk.X, pady=(4, 0))
        tk.Button(
            mill_row,
            text="−",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_machine(-1),
        ).pack(side=tk.LEFT)
        self._machine_value_lbl = tk.Label(
            mill_row,
            text=machine_display_name(self.cfg.active_machine(), self._lang),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
            wraplength=max(120, SCREEN_NATIVE[0] - 160),
            justify="center",
        )
        self._machine_value_lbl.pack(side=tk.LEFT, expand=True, fill=tk.X)
        tk.Button(
            mill_row,
            text="+",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_machine(1),
        ).pack(side=tk.RIGHT)
        self._machine_detail_lbl = tk.Label(
            home,
            text="",
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._machine_detail_lbl.pack(anchor="w", pady=(2, 4))
        self._btn_machine_add = tk.Button(
            home,
            text=t(self._lang, "machine_add"),
            font=small,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            activeforeground="#eeeeee",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=self._show_mill_form,
        )
        self._btn_machine_add.pack(anchor="w", pady=(0, 14), ipady=8)

        pages = (
            ("settings_page_reports", "reports"),
            ("settings_page_gpio", "gpio"),
            ("settings_page_knobs", "knobs"),
        )
        self._btn_page: dict[str, tk.Button] = {}
        for key, page in pages:
            btn = tk.Button(
                home,
                text=t(self._lang, key),
                font=update_font,
                bg="#333333",
                fg="#eeeeee",
                activebackground="#444444",
                activeforeground="#eeeeee",
                relief="flat",
                bd=0,
                highlightthickness=0,
                wraplength=max(200, SCREEN_NATIVE[0] - 80),
                cursor="hand2",
                command=lambda p=page: self._show_config_page(p),
            )
            btn.pack(fill=tk.X, pady=(0, 8), ipady=8)
            self._btn_page[page] = btn

        self._build_section_matrix(reports, small)

        self._config_gpio_lbl = tk.Label(
            gpio,
            text=t(self._lang, "gpio_pins"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_gpio_lbl.pack(anchor="w", pady=(0, 4))
        self._pin_captions: dict[str, tk.Label] = {}
        self._pin_value_lbls: dict[str, tk.Label] = {}
        pins = tk.Frame(gpio, bg="#1a1a1a")
        pins.pack(fill=tk.X, pady=(0, 8))
        pins.columnconfigure(0, weight=1)
        pins.columnconfigure(1, weight=1)
        self._add_pin_stepper(pins, 0, 0, "encoder_clk", "pin_clk", small, update_font)
        self._add_pin_stepper(pins, 0, 1, "encoder_dt", "pin_dt", small, update_font)
        self._add_pin_stepper(
            pins, 1, 0, "encoder_mill_clk", "pin_mill_clk", small, update_font
        )
        self._add_pin_stepper(
            pins, 1, 1, "encoder_mill_dt", "pin_mill_dt", small, update_font
        )
        self._add_pin_stepper(pins, 2, 0, "button_run", "pin_run", small, update_font)
        self._add_pin_stepper(pins, 2, 1, "button_load", "pin_load", small, update_font)
        self._add_pin_stepper(pins, 3, 0, "button_set", "pin_set", small, update_font)
        self._add_pin_stepper(pins, 3, 1, "button_spare", "pin_spare", small, update_font)

        self._config_knob_lbl = tk.Label(
            knobs,
            text=t(self._lang, "encoder_knob"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_knob_lbl.pack(anchor="w", pady=(0, 4))
        swap_row = tk.Frame(knobs, bg="#1a1a1a")
        swap_row.pack(fill=tk.X, pady=(0, 8))
        self._btn_swap_off = tk.Button(
            swap_row,
            text=t(self._lang, "encoder_swap_off"),
            font=small,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_encoder_swap(False),
        )
        self._btn_swap_off.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6), ipady=8)
        self._btn_swap_on = tk.Button(
            swap_row,
            text=t(self._lang, "encoder_swap_on"),
            font=small,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_encoder_swap(True),
        )
        self._btn_swap_on.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0), ipady=8)

        self._config_mill_knob_lbl = tk.Label(
            knobs,
            text=t(self._lang, "encoder_knob_mill"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_mill_knob_lbl.pack(anchor="w", pady=(4, 4))
        mill_swap_row = tk.Frame(knobs, bg="#1a1a1a")
        mill_swap_row.pack(fill=tk.X, pady=(0, 8))
        self._btn_mill_swap_off = tk.Button(
            mill_swap_row,
            text=t(self._lang, "encoder_swap_off"),
            font=small,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_encoder_mill_swap(False),
        )
        self._btn_mill_swap_off.pack(
            side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6), ipady=8
        )
        self._btn_mill_swap_on = tk.Button(
            mill_swap_row,
            text=t(self._lang, "encoder_swap_on"),
            font=small,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda: self._set_encoder_mill_swap(True),
        )
        self._btn_mill_swap_on.pack(
            side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0), ipady=8
        )

        self._config_steps_lbl = tk.Label(
            knobs,
            text=t(self._lang, "encoder_steps"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_steps_lbl.pack(anchor="w")
        steps_row = tk.Frame(knobs, bg="#1a1a1a")
        steps_row.pack(fill=tk.X, pady=(4, 0))
        tk.Button(
            steps_row,
            text="−",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_encoder_steps(-1),
        ).pack(side=tk.LEFT)
        self._steps_value_lbl = tk.Label(
            steps_row,
            text=str(self.cfg.encoder_steps),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
            width=3,
        )
        self._steps_value_lbl.pack(side=tk.LEFT, padx=8)
        tk.Button(
            steps_row,
            text="+",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_encoder_steps(1),
        ).pack(side=tk.LEFT)
        self._config_steps_blurb = tk.Label(
            knobs,
            text=t(self._lang, "encoder_steps_blurb"),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._config_steps_blurb.pack(anchor="w", pady=(4, 8))

        self._config_delay_lbl = tk.Label(
            knobs,
            text=t(self._lang, "button_delay"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._config_delay_lbl.pack(anchor="w")
        delay_row = tk.Frame(knobs, bg="#1a1a1a")
        delay_row.pack(fill=tk.X, pady=(4, 0))
        tk.Button(
            delay_row,
            text="−",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_button_delay(-BUTTON_DELAY_STEP),
        ).pack(side=tk.LEFT)
        self._delay_value_lbl = tk.Label(
            delay_row,
            text=format_button_delay(self.cfg.button_delay),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
            width=6,
        )
        self._delay_value_lbl.pack(side=tk.LEFT, padx=8)
        tk.Button(
            delay_row,
            text="+",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda: self._bump_button_delay(BUTTON_DELAY_STEP),
        ).pack(side=tk.LEFT)
        self._config_delay_blurb = tk.Label(
            knobs,
            text=t(self._lang, "button_delay_blurb"),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._config_delay_blurb.pack(anchor="w", pady=(4, 8))

        foot = tk.Frame(panel, bg="#1a1a1a")
        foot.pack(fill=tk.X, padx=4, pady=(4, 0))
        self._config_saved = tk.Label(
            foot,
            text="",
            font=small,
            bg="#1a1a1a",
            fg=OK,
            wraplength=wrap,
            justify="left",
        )
        self._config_saved.pack(anchor="w")
        self._config_keys = tk.Label(
            foot,
            text=t(self._lang, "settings_keys"),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=wrap,
            justify="left",
        )
        self._config_keys.pack(anchor="w", pady=(4, 0))

        for page_frame in self._config_pages.values():
            bind_mousewheel_tree(page_frame, handler)
        bind_mousewheel(panel, handler)
        self._style_lang_buttons()
        self._style_swap_buttons()
        self._refresh_gpio_labels()
        self._refresh_pack_labels()
        self._show_config_page("home")

    def _current_packs(self) -> dict[str, object]:
        return {
            "load": parse_report_sections(
                self.cfg.report_load, default=SECTIONS_LOAD
            ),
            "set": parse_report_sections(self.cfg.report_set, default=SECTIONS_SET),
            "run": parse_report_sections(self.cfg.report_run, default=SECTIONS_RUN),
        }

    def _build_section_matrix(self, parent: tk.Frame, small) -> None:
        self._pack_updating = False
        self._section_head = tk.Label(
            parent,
            text=t(self._lang, "report_sections"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        self._section_head.pack(anchor="w", pady=(4, 2))
        self._section_safety_lbl = tk.Label(
            parent,
            text=t(self._lang, "section_safety"),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=self._settings_wrap(),
            justify="left",
        )
        self._section_safety_lbl.pack(anchor="w", pady=(0, 6))
        grid = tk.Frame(parent, bg="#1a1a1a")
        grid.pack(fill=tk.X, pady=(0, 8))
        packs = self._current_packs()
        self._pack_vars: dict[str, dict[str, tk.BooleanVar]] = {
            "load": {},
            "set": {},
            "run": {},
        }
        self._pack_checks: dict[str, dict[str, tk.Checkbutton]] = {
            "load": {},
            "set": {},
            "run": {},
        }
        self._section_row_lbls: dict[str, tk.Label] = {}
        self._section_col_lbls: dict[str, tk.Label] = {}
        colors = {"load": "#2e7d32", "set": "#f9a825", "run": "#c62828"}
        for col, kind in enumerate(("load", "set", "run"), start=1):
            lbl = tk.Label(
                grid,
                text=t(self._lang, f"section_col_{kind}"),
                font=small,
                bg="#1a1a1a",
                fg=colors[kind],
            )
            lbl.grid(row=0, column=col, padx=4, pady=(0, 4))
            self._section_col_lbls[kind] = lbl
        for row, key in enumerate(GUI_SECTION_KEYS, start=1):
            name = tk.Label(
                grid,
                text=t(self._lang, f"section_{key}"),
                font=small,
                bg="#1a1a1a",
                fg="#eeeeee",
                anchor="w",
                justify="left",
                wraplength=self._settings_wrap(240),
            )
            name.grid(row=row, column=0, sticky="w", pady=1)
            self._section_row_lbls[key] = name
            for col, kind in enumerate(("load", "set", "run"), start=1):
                var = tk.BooleanVar(value=bool(getattr(packs[kind], key)))
                self._pack_vars[kind][key] = var
                cb = tk.Checkbutton(
                    grid,
                    variable=var,
                    command=self._on_pack_tick,
                    bg="#1a1a1a",
                    fg="#eeeeee",
                    selectcolor="#333333",
                    activebackground="#1a1a1a",
                    activeforeground="#eeeeee",
                    highlightthickness=0,
                    bd=0,
                )
                cb.grid(row=row, column=col)
                self._pack_checks[kind][key] = cb
        reset = tk.Frame(parent, bg="#1a1a1a")
        reset.pack(fill=tk.X, pady=(0, 10))
        self._btn_reset_load = tk.Button(
            reset,
            text=t(self._lang, "section_reset_load"),
            font=small,
            bg="#2e7d32",
            fg="#ffffff",
            activebackground="#388e3c",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: self._reset_pack("load"),
        )
        self._btn_reset_set = tk.Button(
            reset,
            text=t(self._lang, "section_reset_set"),
            font=small,
            bg="#f9a825",
            fg="#111111",
            activebackground="#fbc02d",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: self._reset_pack("set"),
        )
        self._btn_reset_run = tk.Button(
            reset,
            text=t(self._lang, "section_reset_run"),
            font=small,
            bg="#c62828",
            fg="#ffffff",
            activebackground="#e53935",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=lambda: self._reset_pack("run"),
        )
        self._btn_reset_load.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 4), ipady=6)
        self._btn_reset_set.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=4, ipady=6)
        self._btn_reset_run.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(4, 0), ipady=6)
        wheel = getattr(self, "_bind_config_wheel", None)
        if wheel is not None:
            for widget in (grid, reset, parent):
                widget.bind("<MouseWheel>", wheel)
                widget.bind("<Button-4>", wheel)
                widget.bind("<Button-5>", wheel)

    def _pack_from_vars(self, kind: str) -> ReportSections:
        ticks = {
            key: bool(var.get()) for key, var in self._pack_vars[kind].items()
        }
        return ReportSections(**{key: ticks.get(key, False) for key in GUI_SECTION_KEYS})

    def _sync_packs_from_vars(self) -> None:
        self.cfg.report_load = self._pack_from_vars("load").to_csv()
        self.cfg.report_set = self._pack_from_vars("set").to_csv()
        self.cfg.report_run = self._pack_from_vars("run").to_csv()
        self._persist_ui_settings()
        self._arm_idle()

    def _on_pack_tick(self) -> None:
        if self._pack_updating:
            return
        self._sync_packs_from_vars()

    def _reset_pack(self, kind: str) -> None:
        factory = {"load": SECTIONS_LOAD, "set": SECTIONS_SET, "run": SECTIONS_RUN}[kind]
        self._pack_updating = True
        try:
            for key, var in self._pack_vars[kind].items():
                var.set(bool(getattr(factory, key)))
        finally:
            self._pack_updating = False
        self._sync_packs_from_vars()

    def _refresh_pack_labels(self) -> None:
        if not hasattr(self, "_section_head"):
            return
        self._section_head.config(text=self._tr("report_sections"))
        self._section_safety_lbl.config(text=self._tr("section_safety"))
        for kind, lbl in self._section_col_lbls.items():
            lbl.config(text=self._tr(f"section_col_{kind}"))
        for key, lbl in self._section_row_lbls.items():
            lbl.config(text=self._tr(f"section_{key}"))
        self._btn_reset_load.config(text=self._tr("section_reset_load"))
        self._btn_reset_set.config(text=self._tr("section_reset_set"))
        self._btn_reset_run.config(text=self._tr("section_reset_run"))

    def _build_mill_form(self, small, update_font) -> None:
        panel = tk.Frame(
            self,
            bg="#1a1a1a",
            highlightbackground=ACCENT,
            highlightthickness=2,
            padx=6,
            pady=6,
        )
        self._mill = panel
        self._mill_title = tk.Label(
            panel,
            text=t(self._lang, "machine_add_title"),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
        )
        self._mill_title.pack(anchor="w", padx=4)
        body, canvas, inner, handler = self._make_scroll_body(panel)
        self._mill_canvas = canvas
        self._bind_mill_wheel = handler
        body.pack(fill=tk.BOTH, expand=True, pady=(6, 4))

        cols = tk.Frame(inner, bg="#1a1a1a")
        cols.pack(fill=tk.BOTH, expand=True)
        self._mill_field_lbls: list[tuple[tk.Label, str]] = []
        self._mill_entries: dict[str, tk.Entry] = {}
        for key, default in MILL_FORM_SCALARS:
            self._mill_pack_field(cols, key, default, small)
        self._mill_pack_triplet(
            cols, "machine_atc_group", MILL_FORM_ATC, small
        )
        self._mill_pack_triplet(
            cols, "machine_offset_group", MILL_FORM_OFFSET, small
        )
        self._mill_pack_travel(cols, small)

        foot = tk.Frame(panel, bg="#1a1a1a")
        foot.pack(fill=tk.X, padx=4, pady=(4, 0))
        self._mill_err = tk.Label(
            foot,
            text="",
            font=small,
            bg="#1a1a1a",
            fg=ERR,
            wraplength=self._settings_wrap(),
            justify="left",
        )
        self._mill_err.pack(anchor="w", pady=(0, 4))
        row = tk.Frame(foot, bg="#1a1a1a")
        row.pack(fill=tk.X)
        self._btn_mill_cancel = tk.Button(
            row,
            text=t(self._lang, "machine_cancel"),
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self._hide_mill_form,
        )
        self._btn_mill_cancel.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6), ipady=8)
        self._btn_mill_save = tk.Button(
            row,
            text=t(self._lang, "machine_save"),
            font=update_font,
            bg=ACCENT,
            fg="#111111",
            activebackground="#ffd54a",
            relief="flat",
            bd=0,
            cursor="hand2",
            command=self._save_mill_form,
        )
        self._btn_mill_save.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0), ipady=8)
        bind_mousewheel_tree(inner, handler)
        bind_mousewheel(panel, handler)

    def _mill_remember_label(self, lbl: tk.Label, key: str) -> None:
        self._mill_field_lbls.append((lbl, key))

    def _mill_entry(self, parent: tk.Frame, key: str, default: str, font) -> tk.Entry:
        ent = tk.Entry(
            parent,
            font=font,
            bg="#222222",
            fg="#eeeeee",
            insertbackground="#eeeeee",
            relief="flat",
            bd=4,
        )
        if default:
            ent.insert(0, default)
        self._mill_entries[key] = ent
        return ent

    def _mill_pack_field(
        self, panel: tk.Frame, key: str, default: str, small
    ) -> None:
        lbl = tk.Label(
            panel,
            text=t(self._lang, key),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        lbl.pack(anchor="w", pady=(6, 0))
        self._mill_remember_label(lbl, key)
        self._mill_entry(panel, key, default, small).pack(fill=tk.X, ipady=4)

    def _mill_pack_triplet(
        self,
        panel: tk.Frame,
        heading: str,
        keys: tuple[str, ...],
        small,
    ) -> None:
        head = tk.Label(
            panel,
            text=t(self._lang, heading),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        head.pack(anchor="w", pady=(6, 0))
        self._mill_remember_label(head, heading)
        row = tk.Frame(panel, bg="#1a1a1a")
        row.pack(fill=tk.X)
        axis_keys = ("machine_ax_x", "machine_ax_y", "machine_ax_z")
        for i, key in enumerate(keys):
            col = tk.Frame(row, bg="#1a1a1a")
            col.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0 if i == 0 else 4, 0))
            lbl = tk.Label(
                col,
                text=t(self._lang, axis_keys[i]),
                font=small,
                bg="#1a1a1a",
                fg=MUTED,
            )
            lbl.pack(anchor="w")
            self._mill_remember_label(lbl, axis_keys[i])
            self._mill_entry(col, key, "", small).pack(fill=tk.X, ipady=4)

    def _mill_pack_travel(self, panel: tk.Frame, small) -> None:
        head = tk.Label(
            panel,
            text=t(self._lang, "machine_travel_group"),
            font=small,
            bg="#1a1a1a",
            fg="#eeeeee",
        )
        head.pack(anchor="w", pady=(6, 0))
        self._mill_remember_label(head, "machine_travel_group")
        for pair in MILL_FORM_TRAVEL:
            row = tk.Frame(panel, bg="#1a1a1a")
            row.pack(fill=tk.X)
            for i, key in enumerate(pair):
                col = tk.Frame(row, bg="#1a1a1a")
                col.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0 if i == 0 else 4, 0))
                lbl = tk.Label(
                    col,
                    text=t(self._lang, key),
                    font=small,
                    bg="#1a1a1a",
                    fg=MUTED,
                )
                lbl.pack(anchor="w")
                self._mill_remember_label(lbl, key)
                self._mill_entry(col, key, "", small).pack(fill=tk.X, ipady=4)

    def _add_pin_stepper(
        self,
        parent: tk.Frame,
        row: int,
        col: int,
        attr: str,
        label_key: str,
        small,
        update_font,
    ) -> None:
        cell = tk.Frame(parent, bg="#1a1a1a")
        cell.grid(row=row, column=col, sticky="ew", padx=4, pady=3)
        caption = tk.Label(
            cell,
            text=t(self._lang, label_key),
            font=small,
            bg="#1a1a1a",
            fg=MUTED,
            wraplength=max(120, int(self.cfg.width) // 2 - 48),
            justify="left",
            anchor="w",
        )
        caption.pack(anchor="w")
        self._pin_captions[attr] = caption
        controls = tk.Frame(cell, bg="#1a1a1a")
        controls.pack(fill=tk.X)
        tk.Button(
            controls,
            text="−",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda a=attr: self._bump_pin(a, -1),
        ).pack(side=tk.LEFT)
        value = tk.Label(
            controls,
            text=str(getattr(self.cfg, attr)),
            font=update_font,
            bg="#1a1a1a",
            fg=ACCENT,
            width=3,
        )
        value.pack(side=tk.LEFT, padx=6)
        self._pin_value_lbls[attr] = value
        tk.Button(
            controls,
            text="+",
            font=update_font,
            bg="#333333",
            fg="#eeeeee",
            activebackground="#444444",
            relief="flat",
            bd=0,
            width=3,
            cursor="hand2",
            command=lambda a=attr: self._bump_pin(a, 1),
        ).pack(side=tk.LEFT)

    def _tr(self, key: str, **kwargs) -> str:
        return t(self._lang, key, **kwargs)

    def _style_lang_buttons(self) -> None:
        for code, btn in (("pl", self._btn_pl), ("en", self._btn_en)):
            if code == self._lang:
                btn.config(bg=ACCENT, fg="#111111", activebackground="#ffd54a")
            else:
                btn.config(bg="#333333", fg="#eeeeee", activebackground="#444444")

    def _style_swap_buttons(self) -> None:
        pairs = (
            (self._btn_swap_off, not self.cfg.encoder_swap),
            (self._btn_swap_on, self.cfg.encoder_swap),
            (self._btn_mill_swap_off, not self.cfg.encoder_mill_swap),
            (self._btn_mill_swap_on, self.cfg.encoder_mill_swap),
        )
        for btn, active in pairs:
            if active:
                btn.config(bg=ACCENT, fg="#111111", activebackground="#ffd54a")
            else:
                btn.config(bg="#333333", fg="#eeeeee", activebackground="#444444")

    def _refresh_gpio_labels(self) -> None:
        for attr, lbl in self._pin_value_lbls.items():
            lbl.config(text=str(getattr(self.cfg, attr)))
        self._steps_value_lbl.config(text=str(self.cfg.encoder_steps))
        self._delay_value_lbl.config(text=format_button_delay(self.cfg.button_delay))
        mill = self.cfg.active_machine()
        self._machine_value_lbl.config(text=machine_display_name(mill, self._lang))
        self.mill_chip.config(text=machine_display_name(mill, self._lang))
        self._machine_detail_lbl.config(
            text=self._tr(
                "machine_detail",
                rapid=mill.rapid_m_min_label(),
                tchg=mill.tool_change_label(),
            )
        )
        self._style_swap_buttons()
        self._paint_mill_highlight()

    def _ui_settings_values(self) -> dict[str, str]:
        return {
            "language": self._lang,
            "machine": self.cfg.machine_id,
            "encoder_clk": str(self.cfg.encoder_clk),
            "encoder_dt": str(self.cfg.encoder_dt),
            "encoder_swap": "true" if self.cfg.encoder_swap else "false",
            "encoder_steps": str(self.cfg.encoder_steps),
            "encoder_mill_clk": str(self.cfg.encoder_mill_clk),
            "encoder_mill_dt": str(self.cfg.encoder_mill_dt),
            "encoder_mill_swap": "true" if self.cfg.encoder_mill_swap else "false",
            "button_run": str(self.cfg.button_run),
            "button_load": str(self.cfg.button_load),
            "button_set": str(self.cfg.button_set),
            "button_spare": str(self.cfg.button_spare),
            "button_delay": f"{self.cfg.button_delay:.1f}",
            "report_load": self.cfg.report_load,
            "report_set": self.cfg.report_set,
            "report_run": self.cfg.report_run,
        }

    def _assigned_pins(self, *, except_attr: str = "") -> set[int]:
        mapping = {
            "encoder_clk": self.cfg.encoder_clk,
            "encoder_dt": self.cfg.encoder_dt,
            "encoder_mill_clk": self.cfg.encoder_mill_clk,
            "encoder_mill_dt": self.cfg.encoder_mill_dt,
            "button_run": self.cfg.button_run,
            "button_load": self.cfg.button_load,
            "button_set": self.cfg.button_set,
            "button_spare": self.cfg.button_spare,
        }
        return {pin for attr, pin in mapping.items() if attr != except_attr}

    def _bump_pin(self, attr: str, delta: int) -> None:
        used = self._assigned_pins(except_attr=attr)
        current = int(getattr(self.cfg, attr))
        nxt = next_unused_bcm(current, used, delta)
        if nxt == current:
            return
        setattr(self.cfg, attr, nxt)
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._reload_gpio()
        self._arm_idle()

    def _bump_encoder_steps(self, delta: int) -> None:
        nxt = _clamp_encoder_steps(self.cfg.encoder_steps + delta)
        if nxt == self.cfg.encoder_steps:
            return
        self.cfg.encoder_steps = nxt
        self._enc_leftover = 0
        self._mill_leftover = 0
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._arm_idle()

    def _bump_button_delay(self, delta: float) -> None:
        nxt = _clamp_button_delay(self.cfg.button_delay + delta)
        if nxt == self.cfg.button_delay:
            return
        self.cfg.button_delay = nxt
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._arm_idle()

    def _bump_machine(self, delta: int) -> None:
        mills = self.cfg.machines
        if not mills:
            return
        ids = [m.id for m in mills]
        nxt = cycle_choice(ids, self.cfg.machine_id, delta)
        self._select_machine(nxt)

    def _select_machine(self, mill_id: str) -> None:
        if mill_id == self.cfg.machine_id:
            self._paint_mill_highlight()
            return
        self.cfg.machine_id = mill_id
        self._preview_cache.clear()
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._schedule_preview()
        self._paint_mill_highlight()
        self._arm_idle()

    def _refresh_mill_list(self) -> None:
        tree = getattr(self, "mill_list", None)
        if tree is None:
            return
        clear_file_tree(tree)
        for mill in self.cfg.machines:
            tree.insert("", "end", text=machine_display_name(mill, self._lang))
        self._paint_mill_highlight()

    def _paint_mill_highlight(self) -> None:
        tree = getattr(self, "mill_list", None)
        if tree is None:
            return
        children = tree.get_children()
        if not children:
            return
        idx = mill_list_index(self.cfg.machines, self.cfg.machine_id)
        idx = min(max(0, idx), len(children) - 1)
        iid = children[idx]
        tree.selection_set(iid)
        tree.focus(iid)
        tree.see(iid)

    def _on_mill_list_click(self, event: tk.Event) -> str | None:
        if self._wake_hid() or self.gate.asleep:
            return "break"
        if self._dismiss_config():
            self._arm_idle()
            return "break"
        iid = self.mill_list.identify_row(event.y)
        if iid:
            idx = int(self.mill_list.index(iid))
            mills = self.cfg.machines
            if 0 <= idx < len(mills):
                self._select_machine(mills[idx].id)
        self.mill_list.focus_set()
        self._arm_idle()
        return "break"

    def _on_mill_wheel(self, event: tk.Event) -> str:
        if event.delta:
            delta = -1 if event.delta > 0 else 1
        else:
            delta = 1
        if self._wake_hid():
            return "break"
        if self._scroll_open_overlay(event):
            return "break"
        self._bump_machine(delta)
        return "break"

    def _on_mill_wheel_button(self, delta: int) -> str:
        if self._wake_hid():
            return "break"
        if self._mill_open:
            self._mill_canvas.yview_scroll(delta, "units")
            self._arm_idle()
            return "break"
        if self._config_open:
            self._config_canvas.yview_scroll(delta, "units")
            self._arm_idle()
            return "break"
        self._bump_machine(delta)
        return "break"

    def _set_encoder_swap(self, swap: bool) -> None:
        if self.cfg.encoder_swap == swap:
            return
        self.cfg.encoder_swap = swap
        self._enc_leftover = 0
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._arm_idle()

    def _set_encoder_mill_swap(self, swap: bool) -> None:
        if self.cfg.encoder_mill_swap == swap:
            return
        self.cfg.encoder_mill_swap = swap
        self._mill_leftover = 0
        self._refresh_gpio_labels()
        self._persist_ui_settings()
        self._arm_idle()

    def _apply_language(self) -> None:
        self.title(self._tr("app_title_kiosk", version=display_version()))
        self.brand_lbl.config(text=self._tr("brand"))
        self.lang_chip.config(text=self._tr("lang_chip"))
        self.version_lbl.config(text=f"v{display_version()}")
        self._refresh_cad_chip()
        self._keys_hint.config(text=self._tr("keys_hint"))
        self._legend_load.config(text=self._tr("legend_load"))
        self._legend_set.config(text=self._tr("legend_set"))
        self._legend_run.config(text=self._tr("legend_run"))
        self._btn_config_back.config(text=self._tr("settings_back"))
        self._config_blurb.config(text=self._tr("settings_blurb"))
        page_keys = {
            "reports": "settings_page_reports",
            "gpio": "settings_page_gpio",
            "knobs": "settings_page_knobs",
        }
        for page, btn in self._btn_page.items():
            btn.config(text=self._tr(page_keys[page]))
        self._show_config_page(self._config_page)
        self._config_lang_lbl.config(text=self._tr("language"))
        self._btn_pl.config(text=self._tr("lang_pl"))
        self._btn_en.config(text=self._tr("lang_en"))
        self._mill_list_lbl.config(text=self._tr("machine"))
        self._config_machine_lbl.config(text=self._tr("machine"))
        self._btn_machine_add.config(text=self._tr("machine_add"))
        self._config_gpio_lbl.config(text=self._tr("gpio_pins"))
        pin_keys = {
            "encoder_clk": "pin_clk",
            "encoder_dt": "pin_dt",
            "encoder_mill_clk": "pin_mill_clk",
            "encoder_mill_dt": "pin_mill_dt",
            "button_run": "pin_run",
            "button_load": "pin_load",
            "button_set": "pin_set",
            "button_spare": "pin_spare",
        }
        for attr, key in pin_keys.items():
            self._pin_captions[attr].config(text=self._tr(key))
        self._config_knob_lbl.config(text=self._tr("encoder_knob"))
        self._btn_swap_off.config(text=self._tr("encoder_swap_off"))
        self._btn_swap_on.config(text=self._tr("encoder_swap_on"))
        self._config_mill_knob_lbl.config(text=self._tr("encoder_knob_mill"))
        self._btn_mill_swap_off.config(text=self._tr("encoder_swap_off"))
        self._btn_mill_swap_on.config(text=self._tr("encoder_swap_on"))
        self._config_steps_lbl.config(text=self._tr("encoder_steps"))
        self._config_steps_blurb.config(text=self._tr("encoder_steps_blurb"))
        self._config_delay_lbl.config(text=self._tr("button_delay"))
        self._config_delay_blurb.config(text=self._tr("button_delay_blurb"))
        self._config_keys.config(text=self._tr("settings_keys"))
        self._refresh_pack_labels()
        self._mill_title.config(text=self._tr("machine_add_title"))
        for lbl, key in self._mill_field_lbls:
            lbl.config(text=self._tr(key))
        self._btn_mill_cancel.config(text=self._tr("machine_cancel"))
        self._btn_mill_save.config(text=self._tr("machine_save"))
        self._style_lang_buttons()
        self._refresh_gpio_labels()
        self._refresh_mill_list()
        self._refresh_hint()
        self._schedule_preview()
        if self._update_available and self._pending_update is not None and not self._updating:
            self.update_btn.config(text=update_button_label(self._lang, self._pending_update))
        elif not self._updating:
            self.update_btn.config(text=self._tr("update"))

    def _usb_stick_busy(self) -> bool:
        if not self._mounts:
            return False
        path = self._selected()
        if self._print_busy and path is not None and path_on_usb(path, self._mounts):
            return True
        if self._preview_inflight and path is not None and path_on_usb(
            path, self._mounts
        ):
            return True
        return self._models is not None and self._models.usb_busy()

    def _refresh_hint(self) -> None:
        if not self._files:
            self.hint.config(text=self._tr("insert_usb"))
            self._refresh_cad_chip()
            return
        n = len(self._files)
        usb_n = len(self._mounts)
        extra = (
            f"  {self._tr('local_extra', n=len(self.cfg.extra_roots))}"
            if self.cfg.extra_roots
            else ""
        )
        remove = usb_remove_hint(
            self._lang, has_usb=bool(self._mounts), busy=self._usb_stick_busy()
        )
        chip = f"   {remove}" if remove else ""
        self.hint.config(
            text=f"{file_count(self._lang, n)}   {usb_count(usb_n)}{extra}{chip}"
        )
        self._refresh_cad_chip()

    def _cad_reason(self, path: Path | None = None) -> str:
        if path is None:
            path = self._selected()
        return cad_status(
            path, prep=self._models, model_roots=self.cfg.model_roots
        )

    def _cad_chip_color(self, reason: str) -> str:
        if reason == "ready":
            return OK
        if reason == "searching":
            return ACCENT
        if reason == "rendering":
            return ACCENT
        if reason in {"cad_missing", "share_down"}:
            return ERR
        return MUTED

    def _refresh_cad_chip(self) -> None:
        reason = self._cad_reason()
        self.cad_legend_lbl.config(
            text=f"  {cad_status_label(self._lang, reason)}",
            fg=self._cad_chip_color(reason),
        )

    def _set_language(self, lang: str) -> None:
        self._lang = parse_language(lang, default=KIOSK_DEFAULT)
        self.cfg.language = self._lang
        self._apply_language()
        self._persist_ui_settings()

    def _persist_ui_settings(self) -> None:
        overlay = ui_overlay_path()
        updates = self._ui_settings_values()
        try:
            saved = save_kiosk_values(updates, dest=overlay)
        except OSError as exc:
            self._config_saved.config(
                text=self._tr("settings_save_fail", detail=exc), fg=ERR
            )
            return
        if self.cfg.source is not None:
            try:
                save_kiosk_values(
                    updates,
                    dest=self.cfg.source,
                    source=self.cfg.source,
                )
            except OSError:
                pass
        self._config_saved.config(
            text=self._tr("settings_saved", path=str(saved)), fg=OK
        )

    def _reload_machines(self) -> None:
        cfg = load_kiosk_config(self.cfg.source)
        self.cfg.machines = cfg.machines
        if self.cfg.machine_by_id(self.cfg.machine_id) is None:
            self.cfg.machine_id = cfg.machine_id
        self._refresh_mill_list()

    def _show_mill_form(self) -> None:
        self._mill_err.config(text="")
        defaults = {key: default for key, default in MILL_FORM_FIELDS}
        for key, value in defaults.items():
            ent = self._mill_entries[key]
            ent.delete(0, tk.END)
            if value:
                ent.insert(0, value)
        self._mill_open = True
        self._mill.place(relx=0.02, rely=0.02, relwidth=0.96, relheight=0.96)
        self._mill.lift()
        canvas = getattr(self, "_mill_canvas", None)
        if canvas is not None:
            canvas.yview_moveto(0)
        self._mill_entries["machine_name"].focus_set()
        self._arm_idle()

    def _hide_mill_form(self) -> None:
        if not self._mill_open:
            return
        self._mill_open = False
        self._mill.place_forget()
        self._arm_idle()

    def _save_mill_form(self) -> None:
        try:
            mill = mill_from_form_entries(
                self._mill_entries,
                existing_ids={m.id for m in self.cfg.machines},
            )
        except ValueError as exc:
            self._mill_err.config(text=self._tr(str(exc)))
            return
        try:
            persist_machine_profile(mill, extra=self.cfg.source)
        except OSError as exc:
            self._mill_err.config(
                text=self._tr("settings_save_fail", detail=exc)
            )
            return
        self.cfg.machine_id = mill.id
        self._reload_machines()
        self._preview_cache.clear()
        self._hide_mill_form()
        self._persist_ui_settings()
        self._refresh_gpio_labels()
        self._schedule_preview()
        self._config_saved.config(
            text=self._tr("machine_saved", name=mill.name), fg=OK
        )

    def _typing_in_entry(self) -> bool:
        try:
            widget = self.focus_get()
        except tk.TclError:
            return False
        return isinstance(widget, tk.Entry)

    def _show_config_page(self, name: str) -> None:
        if name not in self._config_pages:
            name = "home"
        self._config_page = name
        for page, frame in self._config_pages.items():
            if page == name:
                frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
            else:
                frame.pack_forget()
        titles = {
            "home": "settings",
            "reports": "settings_page_reports",
            "gpio": "settings_page_gpio",
            "knobs": "settings_page_knobs",
        }
        self._config_title.config(text=self._tr(titles[name]))
        if name == "home":
            self._btn_config_back.pack_forget()
        elif not self._btn_config_back.winfo_ismapped():
            self._btn_config_back.pack(side=tk.RIGHT, padx=(8, 0), ipadx=10, ipady=6)
        canvas = getattr(self, "_config_canvas", None)
        if canvas is not None:
            canvas.yview_moveto(0)
            self.after_idle(
                lambda c=canvas: c.configure(scrollregion=c.bbox("all") or (0, 0, 0, 0))
            )
        self._arm_idle()

    def _show_config(self) -> None:
        self._config_open = True
        self._refresh_gpio_labels()
        self._show_config_page("home")
        self._config.place(relx=0.02, rely=0.02, relwidth=0.96, relheight=0.96)
        self._config.lift()
        self._style_lang_buttons()
        self._arm_idle()

    def _hide_config(self) -> None:
        if not self._config_open:
            return
        self._hide_mill_form()
        self._config_open = False
        self._config.place_forget()
        self._claim_input()

    def _toggle_config(self) -> None:
        if self._config_open:
            self._hide_config()
        else:
            self._show_config()

    def _on_config_pointer(self, _event: tk.Event | None = None) -> str:
        if self._wake_hid():
            return "break"
        if self._mill_open:
            self._hide_mill_form()
            self._arm_idle()
            return "break"
        self._toggle_config()
        self._arm_idle()
        return "break"

    def _on_config_key(self) -> str | None:
        if self._wake_hid():
            return "break"
        if self._typing_in_entry():
            return None
        if self._mill_open:
            self._hide_mill_form()
            self._arm_idle()
            return "break"
        self._toggle_config()
        self._arm_idle()
        return "break"

    def _dismiss_config(self) -> bool:
        """Close mill form, then a settings submenu, then settings. True if something was open."""
        if self._mill_open:
            self._hide_mill_form()
            return True
        if not self._config_open:
            return False
        if self._config_page != "home":
            self._show_config_page("home")
            return True
        self._hide_config()
        return True

    def _bind_keys(self) -> None:
        # bind_all: a plugged-in keyboard works even if the listbox has focus.
        handlers = (
            ("<Up>", lambda e: self._on_nav(-1)),
            ("<Down>", lambda e: self._on_nav(1)),
            ("<Left>", lambda e: self._on_nav(-1)),
            ("<Right>", lambda e: self._on_nav(1)),
            ("<Prior>", lambda e: self._on_nav(-1)),
            ("<Next>", lambda e: self._on_nav(1)),
            ("<Key-f>", lambda e: self._on_print(PAPER_80MM)),
            ("<Key-F>", lambda e: self._on_print(PAPER_80MM)),
            ("<Key-m>", lambda e: self._on_print(PAPER_80MM_LOAD)),
            ("<Key-M>", lambda e: self._on_print(PAPER_80MM_LOAD)),
            ("<Key-s>", lambda e: self._on_print(PAPER_80MM_SET)),
            ("<Key-S>", lambda e: self._on_print(PAPER_80MM_SET)),
            ("<Key-u>", lambda e: self._on_update()),
            ("<Key-U>", lambda e: self._on_update()),
            ("<F2>", lambda e: self._on_config_key()),
            ("<Key-c>", lambda e: self._on_config_key()),
            ("<Key-C>", lambda e: self._on_config_key()),
            ("<Escape>", self._on_escape),
            ("<KeyPress>", self._on_keypress),
        )
        self._bound_all = [seq for seq, _ in handlers]
        for seq, fn in handlers:
            self.bind_all(seq, fn)
            for widget in (self, self.listbox, self.mill_list, self.saver):
                widget.bind(seq, fn)

    def _claim_input(self) -> None:
        try:
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass

    def _wake_hid(self) -> bool:
        """True if a keyboard/mouse event was used only to turn the screen on."""
        if self.gate.hid() != "wake":
            return False
        self._hide_saver()
        self._arm_idle()
        self._claim_input()
        return True

    def _on_keypress(self, event: tk.Event) -> str | None:
        if self._wake_hid():
            return "break"
        if event.keysym not in {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R"}:
            self._arm_idle()
        return None

    def _on_nav(self, delta: int) -> str | None:
        if self._wake_hid():
            return "break"
        if self._typing_in_entry():
            return None
        if self._mill_open:
            self._arm_idle()
            return "break"
        if self._config_open:
            if self._config_page == "home":
                self._set_language("en" if self._lang == "pl" else "pl")
            else:
                self._config_canvas.yview_scroll(delta, "units")
            self._arm_idle()
            return "break"
        self._on_encoder(delta)
        return "break"

    def _on_saver_pointer(self, _event: tk.Event) -> str:
        self._wake_hid()
        return "break"

    def _scroll_open_overlay(self, event: tk.Event) -> bool:
        """True if settings or mill overlay ate the wheel."""
        if self._mill_open:
            scroll_canvas(self._mill_canvas, event)
            self._arm_idle()
            return True
        if self._config_open:
            scroll_canvas(self._config_canvas, event)
            self._arm_idle()
            return True
        return False

    def _on_wheel(self, event: tk.Event) -> str:
        if event.delta:
            delta = -1 if event.delta > 0 else 1
        else:
            delta = 1
        if self._wake_hid():
            return "break"
        if self._scroll_open_overlay(event):
            return "break"
        self._on_encoder(delta)
        return "break"

    def _on_wheel_button(self, delta: int) -> str:
        if self._wake_hid():
            return "break"
        if self._mill_open:
            self._mill_canvas.yview_scroll(delta, "units")
            self._arm_idle()
            return "break"
        if self._config_open:
            self._config_canvas.yview_scroll(delta, "units")
            self._arm_idle()
            return "break"
        self._on_encoder(delta)
        return "break"

    def _on_escape(self, _event: tk.Event | None = None) -> str:
        if self._wake_hid():
            return "break"
        if self._dismiss_config():
            self._arm_idle()
            return "break"
        if self.cfg.fullscreen:
            self.attributes("-fullscreen", False)
            self.cfg.fullscreen = False
            self._claim_input()
        else:
            self.destroy()
        return "break"

    def _queue(self, fn) -> None:
        try:
            self.after(0, fn)
        except tk.TclError:
            pass

    def _close_gpio(self) -> None:
        for obj in self._gpio:
            close = getattr(obj, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass
        self._gpio.clear()

    def _reload_gpio(self) -> None:
        self._close_gpio()
        self._enc_leftover = 0
        self._mill_leftover = 0
        self._setup_gpio()

    def _setup_gpio(self) -> None:
        try:
            from gpiozero import Button, RotaryEncoder
        except ImportError:
            return
        prefer_lgpio_factory()
        try:
            try:
                enc = RotaryEncoder(
                    self.cfg.encoder_clk,
                    self.cfg.encoder_dt,
                    bounce_time=0.005,
                )
            except TypeError:
                enc = RotaryEncoder(self.cfg.encoder_clk, self.cfg.encoder_dt)
            enc.when_rotated_clockwise = lambda: self._queue(
                lambda: self._on_encoder_gpio(1)
            )
            enc.when_rotated_counter_clockwise = lambda: self._queue(
                lambda: self._on_encoder_gpio(-1)
            )
            try:
                mill_enc = RotaryEncoder(
                    self.cfg.encoder_mill_clk,
                    self.cfg.encoder_mill_dt,
                    bounce_time=0.005,
                )
            except TypeError:
                mill_enc = RotaryEncoder(
                    self.cfg.encoder_mill_clk, self.cfg.encoder_mill_dt
                )
            mill_enc.when_rotated_clockwise = lambda: self._queue(
                lambda: self._on_mill_encoder_gpio(1)
            )
            mill_enc.when_rotated_counter_clockwise = lambda: self._queue(
                lambda: self._on_mill_encoder_gpio(-1)
            )
            run = Button(self.cfg.button_run, pull_up=True, bounce_time=0.08)
            load = Button(self.cfg.button_load, pull_up=True, bounce_time=0.08)
            sett = Button(self.cfg.button_set, pull_up=True, bounce_time=0.08)
            run.when_pressed = lambda: self._queue(
                lambda: self._on_print(PAPER_80MM)
            )
            load.when_pressed = lambda: self._queue(
                lambda: self._on_print(PAPER_80MM_LOAD)
            )
            sett.when_pressed = lambda: self._queue(
                lambda: self._on_print(PAPER_80MM_SET)
            )
            self._gpio.extend([enc, mill_enc, run, load, sett])
        except Exception as exc:  # GPIO missing or pin busy
            self._set_status(
                self._tr("gpio_off", detail=_gpio_fail_hint(exc, self._lang)),
                error=True,
            )
            return
        # Optional: unconnected spare sits on the internal pull-up and never
        # fires. A failure here must not take down knobs or print buttons.
        try:
            spare = Button(self.cfg.button_spare, pull_up=True, bounce_time=0.08)
            spare.when_pressed = lambda: self._queue(self._on_spare)
            self._gpio.append(spare)
        except Exception:
            pass

    def _on_encoder_gpio(self, delta: int) -> None:
        if self.cfg.encoder_swap:
            delta = -delta
        action = self.gate.encoder()
        if action == "wake":
            self._enc_leftover = 0
            self._mill_leftover = 0
            self._hide_saver()
            self._arm_idle()
            self._claim_input()
            return
        if self._dismiss_config():
            self._enc_leftover = 0
            self._arm_idle()
            return
        moved, self._enc_leftover = encoder_file_delta(
            delta, self._enc_leftover, self.cfg.encoder_steps
        )
        if moved:
            self._on_encoder(moved)
        else:
            self._arm_idle()

    def _on_mill_encoder_gpio(self, delta: int) -> None:
        if self.cfg.encoder_mill_swap:
            delta = -delta
        action = self.gate.encoder()
        if action == "wake":
            self._mill_leftover = 0
            self._enc_leftover = 0
            self._hide_saver()
            self._arm_idle()
            self._claim_input()
            return
        if self._mill_open:
            self._mill_leftover = 0
            self._arm_idle()
            return
        moved, self._mill_leftover = encoder_file_delta(
            delta, self._mill_leftover, self.cfg.encoder_steps
        )
        if moved:
            self._bump_machine(moved)
        else:
            self._arm_idle()

    def _on_spare(self) -> str | None:
        action = self.gate.spare()
        if action == "wake":
            self._hide_saver()
            self._arm_idle()
            self._claim_input()
            return "break"
        if self._idle_job:
            self.after_cancel(self._idle_job)
            self._idle_job = None
        self._show_saver()
        return "break"

    def _roots(self) -> list[Path]:
        return list(self._mounts) + list(self.cfg.extra_roots)

    def _poll_usb(self) -> None:
        mounts = {
            m
            for m in usbwatch.removable_mounts()
            if not is_protected(m, self.cfg.model_roots)
        }
        added = mounts - self._mounts
        self._mounts = mounts
        files = usbwatch.list_nc_files(
            self._roots(),
            max_depth=self.cfg.scan_depth,
            extensions=self.cfg.extensions,
        )
        if added:
            action = self.gate.usb_insert()
            if action == "wake":
                self._hide_saver()
            self._set_files(files, keep_highlight=True)
            self._arm_idle()
            self._claim_input()
        elif files != self._files:
            self._set_files(files, keep_highlight=True)
        else:
            self._reload_highlighted()
            self._sync_model_labels()
            self._refresh_hint()
        self._poll_job = self.after(max(200, self.cfg.usb_poll_ms), self._poll_usb)

    def _label_for(self, path: Path, names: list[str]) -> str:
        label = path.name
        if names.count(path.name) > 1:
            label = f"{path.parent.name}/{path.name}"
        return label

    def _cad_ready_for(self, path: Path) -> bool:
        return self._models is not None and self._models.is_ready(path)

    def _set_files(self, files: list[Path], *, keep_highlight: bool) -> None:
        current = self._selected()
        self._files = files
        if self._models is not None:
            self._models.set_files(files)
        clear_file_tree(self.listbox)
        names = [p.name for p in files]
        for path in files:
            insert_file_row(
                self.listbox,
                self._label_for(path, names),
                ready=self._cad_ready_for(path),
                ready_img=self._cad_ready,
                empty_img=self._cad_empty,
            )
        self._refresh_hint()
        if not files:
            self._index = 0
            self._clear_preview()
            return
        if keep_highlight and current in files:
            self._index = files.index(current)
        else:
            self._index = min(self._index, len(files) - 1)
        self._paint_highlight()

    def _sync_model_labels(self) -> None:
        if self._models is None or not self._files:
            return
        names = [p.name for p in self._files]
        changed = False
        children = self.listbox.get_children()
        if len(children) != len(self._files):
            return
        for i, path in enumerate(self._files):
            iid = children[i]
            label = self._label_for(path, names)
            ready = self._cad_ready_for(path)
            try:
                current = self.listbox.item(iid, "text")
            except tk.TclError:
                return
            if current != label or row_is_ready(self.listbox, iid) != ready:
                apply_file_row(
                    self.listbox,
                    iid,
                    label,
                    ready=ready,
                    ready_img=self._cad_ready,
                    empty_img=self._cad_empty,
                )
                changed = True
        if changed:
            self._paint_highlight()

    def _selected(self) -> Path | None:
        if not self._files:
            return None
        if not (0 <= self._index < len(self._files)):
            return None
        return self._files[self._index]

    def _paint_highlight(self) -> None:
        if not self._files:
            return
        self._index %= len(self._files)
        children = self.listbox.get_children()
        if not children:
            return
        iid = children[self._index]
        self.listbox.selection_set(iid)
        self.listbox.focus(iid)
        self.listbox.see(iid)
        self._schedule_preview()

    def _path_key(self, path: Path) -> str | None:
        try:
            return str(path.resolve())
        except OSError:
            return None

    def _cached_result(self, path: Path) -> ParseResult | None:
        key = self._path_key(path)
        stamp = file_stamp(path)
        if key is None or stamp is None:
            return None
        hit = self._preview_cache.get(key)
        if hit is None:
            return None
        stored, mill, result = hit
        if stored != stamp or mill != self.cfg.machine_id:
            return None
        return result

    def _store_result(self, path: Path, result: ParseResult) -> None:
        key = self._path_key(path)
        stamp = file_stamp(path)
        if key is None or stamp is None:
            return
        self._preview_cache[key] = (stamp, self.cfg.machine_id, result)
        while len(self._preview_cache) > PREVIEW_CACHE_MAX:
            self._preview_cache.pop(next(iter(self._preview_cache)))

    def _reload_highlighted(self) -> None:
        """Re-parse if the highlighted .nc was overwritten while the stick is in."""
        path = self._selected()
        if path is None:
            return
        key = self._path_key(path)
        stamp = file_stamp(path)
        hit = self._preview_cache.get(key) if key else None
        cached_stamp = hit[0] if hit is not None else None
        if not preview_cache_stale(cached_stamp, stamp):
            return
        if cached_stamp is not None and key is not None:
            self._preview_cache.pop(key, None)
            if self._models is not None:
                self._models.invalidate(path)
        if (
            self._preview_inflight
            and self._preview_busy_key == key
            and self._preview_busy_stamp == stamp
        ):
            return
        if (
            self._preview_job is not None
            and self._preview_busy_key == key
            and self._preview_scheduled_stamp == stamp
        ):
            return
        self._schedule_preview()

    def _parse_path(self, path: Path) -> ParseResult:
        hit = self._cached_result(path)
        if hit is not None:
            return hit
        result = parse_nc_file(path, machine=self.cfg.active_machine())
        self._store_result(path, result)
        return result

    def _hide_iso(self) -> None:
        self._iso_photo = None
        self._iso_path = None
        self.iso_label.config(image="")
        self.iso_label.pack_forget()

    def _iso_limits(self) -> tuple[int, int]:
        pane = getattr(self, "_preview_pane", None)
        pw = ph = 0
        prev_h = 0
        if pane is not None:
            try:
                pw = int(pane.winfo_width())
                ph = int(pane.winfo_height())
            except tk.TclError:
                pw = ph = 0
        try:
            if self.preview.winfo_ismapped():
                prev_h = int(self.preview.winfo_reqheight())
        except tk.TclError:
            prev_h = 0
        if pw < 40 or ph < 40:
            return iso_preview_max(560, 320, max(prev_h, 48))
        return iso_preview_max(pw, ph, prev_h)

    def _on_preview_pane_configure(self, event: tk.Event) -> None:
        wrap = max(80, int(event.width) - 8)
        self.preview.config(wraplength=wrap)
        if self._iso_path is None:
            return
        if self._iso_fit_job is not None:
            try:
                self.after_cancel(self._iso_fit_job)
            except tk.TclError:
                pass
        self._iso_fit_job = self.after(50, self._refit_iso)

    def _refit_iso(self) -> None:
        self._iso_fit_job = None
        png = self._iso_path
        if png is None:
            return
        max_w, max_h = self._iso_limits()
        photo = step_photo(self, png, max_width=max_w, max_height=max_h)
        if photo is None:
            self._hide_iso()
            return
        self._iso_photo = photo
        self.iso_label.config(image=photo)
        if not self.iso_label.winfo_ismapped():
            self.iso_label.pack(anchor="nw", pady=(6, 0))

    def _refresh_iso(self, path: Path | None) -> None:
        if path is None or self._models is None:
            self._hide_iso()
            return
        images = self._models.ready_images(path)
        if not images:
            self._hide_iso()
            return
        png = images[0]
        max_w, max_h = self._iso_limits()
        if self._iso_path == png and self._iso_photo is not None:
            if self.iso_label.winfo_ismapped():
                return
        photo = step_photo(self, png, max_width=max_w, max_height=max_h)
        if photo is None:
            self._hide_iso()
            return
        self._iso_photo = photo
        self._iso_path = png
        self.iso_label.config(image=photo)
        if not self.iso_label.winfo_ismapped():
            self.iso_label.pack(anchor="nw", pady=(6, 0))

    def _clear_preview(self) -> None:
        self._preview_gen += 1
        if self._preview_job:
            self.after_cancel(self._preview_job)
            self._preview_job = None
        self._preview_scheduled_stamp = None
        self.preview.config(text="", fg=ACCENT)
        self._hide_iso()

    def _show_preview(self, result: ParseResult, path: Path) -> None:
        reason = self._cad_reason(path)
        self.preview.config(
            text=format_kiosk_preview(
                result, lang=self._lang, cad_reason=reason
            ),
            fg=ACCENT,
        )
        self._refresh_cad_chip()
        self._refresh_iso(path)

    def _schedule_preview(self) -> None:
        self._preview_gen += 1
        if self._preview_job:
            self.after_cancel(self._preview_job)
            self._preview_job = None
        path = self._selected()
        if path is None:
            self._preview_scheduled_stamp = None
            self._preview_busy_key = None
            self.preview.config(text="", fg=ACCENT)
            self._hide_iso()
            return
        self._preview_busy_key = self._path_key(path)
        self._preview_scheduled_stamp = file_stamp(path)
        self._refresh_iso(path)
        hit = self._cached_result(path)
        if hit is not None:
            self._show_preview(hit, path)
            return
        gen = self._preview_gen
        self._preview_job = self.after(
            PREVIEW_DEBOUNCE_MS, lambda: self._kick_preview(path, gen)
        )

    def _kick_preview(self, path: Path, gen: int) -> None:
        self._preview_job = None
        if gen != self._preview_gen:
            return
        selected = self._selected()
        if selected is None or self._path_key(selected) != self._path_key(path):
            return
        hit = self._cached_result(path)
        if hit is not None:
            self._show_preview(hit, path)
            return
        self.preview.config(text=self._tr("preview_reading"), fg=MUTED)
        self._preview_inflight += 1
        self._preview_busy_key = self._path_key(path)
        self._preview_busy_stamp = file_stamp(path)
        self._refresh_hint()
        threading.Thread(
            target=self._preview_worker, args=(path, gen), daemon=True
        ).start()

    def _preview_worker(self, path: Path, gen: int) -> None:
        result: ParseResult | None = None
        err: str | None = None
        try:
            result = parse_nc_file(path, machine=self.cfg.active_machine())
        except Exception as exc:  # shop-floor: stay up
            err = str(exc)
        self._queue(lambda: self._apply_preview(path, gen, result, err))

    def _apply_preview(
        self,
        path: Path,
        gen: int,
        result: ParseResult | None,
        err: str | None,
    ) -> None:
        self._preview_inflight = max(0, self._preview_inflight - 1)
        if self._preview_inflight == 0:
            self._preview_busy_stamp = None
        self._refresh_hint()
        if gen != self._preview_gen:
            return
        selected = self._selected()
        if selected is None or self._path_key(selected) != self._path_key(path):
            return
        if err or result is None:
            self.preview.config(
                text=self._tr("preview_fail", name=path.name), fg=ERR
            )
            self._refresh_iso(path)
            return
        self._store_result(path, result)
        self._show_preview(result, path)

    def _on_encoder(self, delta: int) -> None:
        action = self.gate.encoder()
        if action == "wake":
            self._hide_saver()
            self._arm_idle()
            self._claim_input()
            return
        if self._dismiss_config():
            self._arm_idle()
            return
        if not self._files:
            self._arm_idle()
            return
        self._index = wrap_index(self._index, delta, len(self._files))
        self._paint_highlight()
        self._arm_idle()

    def _on_list_click(self, event: tk.Event) -> str | None:
        if self._wake_hid() or self.gate.asleep:
            return "break"
        if self._dismiss_config():
            self._arm_idle()
            return "break"
        iid = self.listbox.identify_row(event.y)
        if iid:
            self._index = int(self.listbox.index(iid))
            self._paint_highlight()
            self._arm_idle()
        self.listbox.focus_set()
        return "break"

    def _start_update_check(self) -> None:
        if self._update_check_inflight or self._updating or self._update_available:
            return
        self._update_check_inflight = True
        threading.Thread(target=self._check_update_worker, daemon=True).start()

    def _check_update_worker(self) -> None:
        from .update import check_for_update

        status = None
        try:
            status = check_for_update()
        except Exception:
            status = None

        def done() -> None:
            self._update_check_inflight = False
            if status is not None:
                self._apply_update_status(status)

        self._queue(done)

    def _apply_update_status(self, status: UpdateCheck) -> None:
        if not status.available or self._updating:
            return
        self._update_available = True
        self._pending_update = status
        label = update_button_label(self._lang, status)
        try:
            mapped = self.update_btn.winfo_ismapped()
        except tk.TclError:
            return
        self.update_btn.config(text=label)
        if not mapped:
            self.update_btn.pack(fill=tk.X, pady=(0, 6), before=self._keys_hint)
        if status.new_version and version_key(status.new_version) > version_key(
            status.current_version
        ):
            self._set_status(
                self._tr(
                    "update_status",
                    current=status.current_version,
                    new=status.new_version,
                )
            )
        else:
            self._set_status(self._tr("update_available"))

    def _on_update(self, _event: tk.Event | None = None) -> str | None:
        if self._wake_hid():
            return "break"
        if self._typing_in_entry():
            return None
        if self._dismiss_config():
            self._arm_idle()
            return "break"
        if not self._update_available or self._updating:
            return "break"
        self._arm_idle()
        self._updating = True
        self.update_btn.config(state=tk.DISABLED, text=self._tr("updating"))
        self._set_status(self._tr("update_progress"))
        threading.Thread(target=self._update_worker, daemon=True).start()
        return "break"

    def _update_worker(self) -> None:
        from .update import perform_update

        code = perform_update()
        self._queue(lambda: self._update_done(code))

    def _update_done(self, code: int) -> None:
        try:
            if code == 0:
                self._update_available = False
                self._pending_update = None
                self.update_btn.pack_forget()
                self.update_btn.config(state=tk.NORMAL, text=self._tr("update"))
                self._updating = False
                self._set_status(self._tr("update_restarting"))
                return
            self._updating = False
            retry = (
                update_button_label(self._lang, self._pending_update)
                if self._pending_update is not None
                else self._tr("update")
            )
            self.update_btn.config(state=tk.NORMAL, text=retry)
            if code == 2:
                self._update_available = False
                self._pending_update = None
                self.update_btn.pack_forget()
                self._set_status(self._tr("update_frozen"), error=True)
                return
            self._set_status(
                self._tr("update_failed"),
                error=True,
            )
        except tk.TclError:
            pass

    def _on_print(self, paper: str) -> str | None:
        if self._updating:
            self._set_status(self._tr("busy_update"), error=True)
            return "break"
        if self._typing_in_entry():
            return None
        if self._dismiss_config():
            self._arm_idle()
            return "break"
        if not self.gate.allow_print():
            return None
        if print_is_locked(self._print_busy, self._print_lock_until, time.monotonic()):
            self._arm_idle()
            self._set_status(self._tr("print_wait"))
            return "break"
        self._arm_idle()
        path = self._selected()
        if path is None:
            self._set_status(self._tr("no_file"), error=True)
            return "break"
        block = printer_block_key(query_printer_status(self.cfg.printer_device))
        if block:
            self._printer_key = block
            self._set_status(self._tr(block), error=True, hold=True)
            return "break"
        kind_key = {
            PAPER_80MM_LOAD: "print_kind_load",
            PAPER_80MM_SET: "print_kind_set",
        }.get(normalize_paper(paper), "print_kind_run")
        kind = self._tr(kind_key)
        self._print_busy = True
        self._refresh_hint()
        self._set_status(self._tr("printing", kind=kind, name=path.name))
        self.update_idletasks()
        try:
            result = self._parse_path(path)
            secs = self.cfg.sections_for(paper)
            text = format_report(result, paper=paper, lang=self._lang, sections=secs)
            images: list[Path] = []
            if self._models is not None:
                images = self._models.ready_images(path)
            images = ticket_image_paths(result, images, secs)
            route = print_ticket(
                text,
                queue=self.cfg.printer_queue,
                device=self.cfg.printer_device,
                image_paths=images,
            )
            self._printer_key = None
            self._set_status(self._tr("printed", name=path.name, route=route))
        except Exception as exc:  # shop-floor: stay up
            self._set_status(self._tr("print_fail", detail=exc), error=True)
        finally:
            self._print_busy = False
            self._print_lock_until = time.monotonic() + self.cfg.button_delay
            self._refresh_hint()
        return "break"

    def _poll_printer(self) -> None:
        self._printer_job = None
        try:
            if (
                not self._print_busy
                and not self._updating
                and not self.gate.asleep
            ):
                self._apply_printer_status(
                    query_printer_status(self.cfg.printer_device)
                )
        except tk.TclError:
            return
        try:
            self._printer_job = self.after(2000, self._poll_printer)
        except tk.TclError:
            pass

    def _apply_printer_status(self, status: PrinterStatus) -> None:
        key = printer_block_key(status)
        if key:
            if self._printer_key != key:
                self._printer_key = key
                self._set_status(self._tr(key), error=True, hold=True)
            return
        if self._printer_key:
            self._printer_key = None
            self.status.config(text="")

    def _set_status(self, text: str, *, error: bool = False, hold: bool = False) -> None:
        self.status.config(text=text, fg=ERR if error else OK)
        if self._status_job:
            self.after_cancel(self._status_job)
            self._status_job = None
        if hold or self._updating:
            return
        self._status_job = self.after(8000, lambda: self.status.config(text=""))

    def _arm_idle(self) -> None:
        if self._idle_job:
            self.after_cancel(self._idle_job)
            self._idle_job = None
        if not self.gate.enabled or self.gate.asleep:
            return
        delay = max(1, int(self.cfg.idle_seconds * 1000))
        self._idle_job = self.after(delay, self._idle_timeout)

    def _idle_timeout(self) -> None:
        self._idle_job = None
        if self.gate.sleep():
            self._show_saver()

    def _show_saver(self) -> None:
        self._hide_mill_form()
        if self._config_open:
            self._config_open = False
            self._config.place_forget()
        self.saver.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.saver.lift()
        try:
            self.saver.focus_set()
            self.saver.focus_force()
        except tk.TclError:
            pass
        _dpms("off")

    def _hide_saver(self) -> None:
        was_up = False
        try:
            was_up = bool(self.saver.winfo_ismapped())
        except tk.TclError:
            pass
        _dpms("on")
        self.saver.place_forget()
        self._claim_input()
        if was_up:
            self._start_update_check()

    def destroy(self) -> None:
        for seq in self._bound_all:
            try:
                self.unbind_all(seq)
            except tk.TclError:
                pass
        if self._idle_job:
            try:
                self.after_cancel(self._idle_job)
            except tk.TclError:
                pass
        if self._poll_job:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
        if self._printer_job:
            try:
                self.after_cancel(self._printer_job)
            except tk.TclError:
                pass
        self._close_gpio()
        if self._models is not None:
            try:
                self._models.close()
            except Exception:
                pass
        super().destroy()


def run_kiosk(config_path: Path | None = None) -> None:
    cfg = load_kiosk_config(config_path)
    app = KioskApp(cfg)
    app.mainloop()
