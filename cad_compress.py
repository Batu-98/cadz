"""
CADZ - Domain-specific high-precision 2D CAD geometry compressor.

Extracts 2D geometry from DWG/DXF files together with its properties (layer,
colour, linetype, lineweight), text alignment and dimensions, deduplicates
identical and mirrored polylines, applies micron-level integer quantization +
delta + ZigZag Varint encoding, and compresses with LZMA + CRC32 integrity
verification.

MIT License - Copyright (c) 2026 Batuhan Ozmen
"""

import argparse
import fnmatch
import glob
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
import ezdxf
from ezdxf.entities import DimStyleOverride
from ezdxf.entities import dimstyle as _ezdxf_dimstyle
from ezdxf.render.arrows import ARROWS
from ezdxf.enums import TextEntityAlignment

MAGIC = b"CADZ"
VERSION = 3              # version 2 files are still readable
ARCHIVE_VERSION = 4      # container holding several version 3 drawings
SCALE = 1000.0          # 0.001 mm (1 micron) precision
BULGE_SCALE = 1_000_000.0
ANGLE_SCALE = 10_000.0  # 0.0001 degree precision
FLOAT_SCALE = 1_000_000.0  # generic fixed-point factor for style values
DIM_SCALE = 1_000_000.0    # dimension definition points: fine enough that
                           # the re-measured value never rounds differently

BYBLOCK, BYLAYER = 0, 256
LW_BYLAYER, LW_BYBLOCK, LW_DEFAULT = -1, -2, -3
BASE_LINETYPES = ("Continuous", "ByLayer", "ByBlock")
FALLBACK_PATTERN = (1.0, 0.5, -0.25, 0.0, -0.25)
DIM_POINTS = (
    "defpoint", "text_midpoint", "insert",
    "defpoint2", "defpoint3", "defpoint4", "defpoint5",
)
DIM_FLOATS = (
    "angle", "oblique_angle", "text_rotation", "leader_length",
    "horizontal_direction",
)

SUPPORTED_TYPES = frozenset(
    ("LWPOLYLINE", "POLYLINE", "LINE", "CIRCLE", "ARC", "TEXT", "MTEXT", "DIMENSION")
)

AUTOCAD_CONSOLES = [
    r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
    r"C:\Program Files\Autodesk\AutoCAD 2026\accoreconsole.exe",
    r"C:\Program Files\Autodesk\AutoCAD 2025\accoreconsole.exe",
    r"C:\Program Files\Autodesk\AutoCAD 2024\accoreconsole.exe",
]


def find_accoreconsole() -> str | None:
    """Return path to an installed AutoCAD Core Console, or None."""
    for path in AUTOCAD_CONSOLES:
        if os.path.exists(path):
            return path
    # Any other installed release (older or newer), newest first.
    roots = {os.environ.get("ProgramFiles", r"C:\Program Files"), r"C:\Program Files"}
    found = []
    for root in roots:
        found += glob.glob(os.path.join(root, "Autodesk", "AutoCAD *", "accoreconsole.exe"))
    return max(found, key=lambda p: os.path.basename(os.path.dirname(p))) if found else None


# Limits for the external DWG converter.  A damaged or unusual drawing can make
# it allocate memory without end (tens of GB) and take the whole machine down,
# so it is watched and stopped.  0 disables a limit.  Overridable with the
# environment variables CADZ_MAX_MEMORY_MB / CADZ_TIMEOUT or the CLI options.
CONVERTER_MEMORY_LIMIT_MB = 6144
CONVERTER_TIMEOUT_S = 600
_POLL_INTERVAL_S = 0.25


class ConverterError(RuntimeError):
    """The external DWG converter failed or had to be stopped."""


def _limit(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ[name]))
    except (KeyError, ValueError):
        return default


def _process_memory(proc: subprocess.Popen) -> int:
    """Memory used by a running child process in bytes (0 if unknown)."""
    if os.name != "nt":
        try:  # Linux: resident set size
            with open(f"/proc/{proc.pid}/statm", encoding="ascii") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            return 0
    try:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        get_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if not get_info(int(proc._handle), ctypes.byref(counters), counters.cb):
            return 0
        return max(counters.WorkingSetSize, counters.PrivateUsage)
    except Exception:
        return 0


def _run_converter(cmd: list[str], what: str) -> None:
    """Run an external converter; stop it if it runs away.

    Raises ConverterError when the process exceeds the memory limit or the
    time limit, or exits with an error.  The process never outlives the call.
    """
    memory_limit = _limit("CADZ_MAX_MEMORY_MB", CONVERTER_MEMORY_LIMIT_MB) * 1024 * 1024
    timeout = _limit("CADZ_TIMEOUT", CONVERTER_TIMEOUT_S)
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    start = time.monotonic()
    reason = None
    try:
        while True:
            try:
                proc.wait(timeout=_POLL_INTERVAL_S)
                break
            except subprocess.TimeoutExpired:
                pass
            if memory_limit and _process_memory(proc) > memory_limit:
                reason = f"used more than {memory_limit / 1024 ** 2:.0f} MB of memory"
                break
            if timeout and time.monotonic() - start > timeout:
                reason = f"did not finish within {timeout:.0f} s"
                break
    finally:
        # Also reached on Ctrl+C: never leave the converter running.
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
    if reason:
        raise ConverterError(
            f"DWG converter stopped while {what}: it {reason}. "
            "The drawing may be damaged; open it in the CAD program, run AUDIT/PURGE "
            "and save it again, or raise the limit (--max-memory / --timeout)."
        )
    if proc.returncode:
        raise ConverterError(f"DWG converter failed while {what} (exit code {proc.returncode}).")


def dwg_to_temp_dxf(dwg_path: str, tmp_dir: str) -> str:
    """Convert a DWG file to a temporary DXF using AutoCAD Core Console or ODAFC."""
    console = find_accoreconsole()
    if console:
        dxf_out = os.path.join(tmp_dir, "temp_extract.dxf")
        scr_path = os.path.join(tmp_dir, "extract.scr")
        tmp_dwg = os.path.join(tmp_dir, "input.dwg")
        shutil.copy2(dwg_path, tmp_dwg)
        with open(scr_path, "w", encoding="ascii") as f:
            f.write(f'_SAVEAS\nDXF\n16\n"{dxf_out}"\n_QUIT\n_Y\n')
        _run_converter(
            [console, "/i", tmp_dwg, "/s", scr_path, "/l", "en-US"],
            f"reading {os.path.basename(dwg_path)}",
        )
        if not os.path.exists(dxf_out):
            raise ConverterError(f"DWG converter produced no output for {os.path.basename(dwg_path)}.")
        return dxf_out

    try:
        from ezdxf.addons import odafc

        if odafc.is_installed():
            dxf_out = os.path.join(tmp_dir, "temp_extract.dxf")
            odafc.convert(dwg_path, dxf_out, version="R2018")
            return dxf_out
    except Exception:
        pass

    raise RuntimeError(
        "No DWG converter found (AutoCAD Core Console or ODA File Converter). "
        "Please pass a .dxf file instead."
    )


def dxf_to_dwg(dxf_path: str, dwg_out: str) -> None:
    """Convert a DXF file to DWG using AutoCAD Core Console."""
    console = find_accoreconsole()
    if not console:
        raise RuntimeError("AutoCAD Core Console not found for DWG export.")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        tmp_dxf = os.path.join(tmp_dir, "in.dxf")
        tmp_dwg = os.path.join(tmp_dir, "out.dwg")
        scr_path = os.path.join(tmp_dir, "to_dwg.scr")
        shutil.copy2(dxf_path, tmp_dxf)
        with open(scr_path, "w", encoding="ascii") as f:
            f.write(f'_ZOOM\n_E\n_SAVEAS\n2018\n"{tmp_dwg}"\n_QUIT\n_Y\n')
        _run_converter(
            [console, "/i", tmp_dxf, "/s", scr_path, "/l", "en-US"],
            f"writing {os.path.basename(dwg_out)}",
        )
        if not os.path.exists(tmp_dwg):
            raise ConverterError(f"DWG converter produced no output for {os.path.basename(dwg_out)}.")
        shutil.copy2(tmp_dwg, dwg_out)


def encode_varint(n: int) -> bytes:
    """ZigZag + unsigned LEB128 varint encoding for signed integers."""
    zz = (n << 1) ^ (n >> 63)
    out = bytearray()
    while zz >= 0x80:
        out.append((zz & 0x7F) | 0x80)
        zz >>= 7
    out.append(zz & 0x7F)
    return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode ZigZag LEB128 varint from buf[pos:]."""
    zz = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        zz |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    val = (zz >> 1) ^ -(zz & 1)
    return val, pos


class _Writer:
    """Append-only payload section."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def i(self, n: int) -> None:
        self.buf += encode_varint(int(n))

    def b(self, n: int) -> None:
        self.buf.append(n & 0xFF)

    def s(self, text: str) -> None:
        raw = text.encode("utf-8")
        self.buf += encode_varint(len(raw)) + raw

    def f(self, value: float) -> None:
        """Float as a fixed-point varint (1e-6 resolution)."""
        self.buf += encode_varint(round(value * FLOAT_SCALE))

    def d(self, value: float) -> None:
        self.buf += struct.pack("<d", value)

    def kv(self, attribs: dict) -> None:
        """Typed {name: int | float | str} map."""
        items = [(k, v) for k, v in attribs.items() if isinstance(v, (int, float, str))]
        self.i(len(items))
        for key, value in items:
            self.s(key)
            if isinstance(value, str):
                self.b(2)
                self.s(value)
            elif isinstance(value, float):
                self.b(1)
                self.d(value)
            else:
                self.b(0)
                self.i(value)


class _Reader:
    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def i(self) -> int:
        val, self.pos = decode_varint(self.buf, self.pos)
        return val

    def b(self) -> int:
        val = self.buf[self.pos]
        self.pos += 1
        return val

    def s(self) -> str:
        n = self.i()
        val = self.buf[self.pos : self.pos + n].decode("utf-8")
        self.pos += n
        return val

    def f(self) -> float:
        return self.i() / FLOAT_SCALE

    def d(self) -> float:
        (val,) = struct.unpack_from("<d", self.buf, self.pos)
        self.pos += 8
        return val

    def kv(self) -> dict:
        out = {}
        for _ in range(self.i()):
            key = self.s()
            kind = self.b()
            out[key] = self.s() if kind == 2 else self.d() if kind == 1 else self.i()
        return out


def _normalize_poly(raw_pts: list[tuple[float, float, float]]):
    """Normalize polyline vertices to (0, 0) bounding-box origin."""
    qpts = [
        (round(x * SCALE), round(y * SCALE), round(b * BULGE_SCALE))
        for x, y, b in raw_pts
    ]
    min_x = min(p[0] for p in qpts)
    min_y = min(p[1] for p in qpts)
    max_x = max(p[0] for p in qpts)
    max_y = max(p[1] for p in qpts)
    w = max_x - min_x
    h = max_y - min_y
    norm = tuple((x - min_x, y - min_y, b) for x, y, b in qpts)
    return min_x, min_y, w, h, norm


def _ocs_flip(entity) -> bool | None:
    """Classify the entity's OCS from its extrusion vector.

    Returns False for +Z (OCS == WCS), True for -Z (OCS X axis is mirrored, as
    produced by MIRROR and negatively scaled INSERTs), and None for a tilted
    extrusion, which a 2D format cannot represent.
    """
    if not entity.dxf.hasattr("extrusion"):
        return False
    ext = entity.dxf.extrusion
    mag = (ext.x * ext.x + ext.y * ext.y + ext.z * ext.z) ** 0.5
    if mag == 0.0:
        return False
    if abs(ext.x) > 1e-6 * mag or abs(ext.y) > 1e-6 * mag:
        return None
    return ext.z < 0.0


def format_skipped(skipped: dict[str, int]) -> str:
    """Format a {entity type: count} map as 'ELLIPSE x2, SPLINE x1'."""
    return ", ".join(f"{name} x{cnt}" for name, cnt in sorted(skipped.items()))


def _own_props(entity) -> tuple:
    """(layer, color, true_color, linetype, lineweight, ltscale) as stored."""
    d = entity.dxf
    return (
        d.get("layer", "0"),
        d.get("color", BYLAYER),
        d.get("true_color") if d.hasattr("true_color") else None,
        d.get("linetype", "ByLayer"),
        d.get("lineweight", LW_BYLAYER),
        d.get("ltscale", 1.0),
    )


def _resolve_props(entity, parent: tuple | None, layer_defaults) -> tuple:
    """Entity properties with ByBlock / layer "0" resolved through its INSERT.

    ``layer_defaults(name)`` returns the (color, linetype, lineweight) of a
    layer; it is needed when a ByBlock value inherits "ByLayer" from an INSERT
    that sits on a different layer than the entity.
    """
    layer, color, true_color, linetype, lineweight, ltscale = _own_props(entity)
    if parent is None:
        return layer, color, true_color, linetype, lineweight, ltscale

    p_layer, p_color, p_true_color, p_linetype, p_lineweight, _ = parent
    if layer == "0":
        layer = p_layer
    foreign = layer != p_layer
    if color == BYBLOCK:
        color, true_color = p_color, p_true_color
        if color == BYLAYER and foreign:
            color = abs(layer_defaults(p_layer)[0]) or 7
    if linetype.upper() == "BYBLOCK":
        linetype = p_linetype
        if linetype.upper() == "BYLAYER" and foreign:
            linetype = layer_defaults(p_layer)[1]
    if lineweight == LW_BYBLOCK:
        lineweight = p_lineweight
        if lineweight == LW_BYLAYER and foreign:
            lineweight = layer_defaults(p_layer)[2]
    return layer, color, true_color, linetype, lineweight, ltscale


def _iter_entities(entity, skipped: dict[str, int], layer_defaults, parent=None, depth: int = 0):
    """Yield (entity, resolved properties, depth), expanding INSERT blocks.

    Everything that cannot be yielded is counted per type into ``skipped``.
    """

    def count(name: str, n: int = 1) -> None:
        if n:
            skipped[name] = skipped.get(name, 0) + n

    props = _resolve_props(entity, parent, layer_defaults)
    if entity.dxftype() != "INSERT":
        yield entity, props, depth
        return
    if depth > 16:
        count("INSERT (nesting too deep)")
        return
    # Attached attributes are not part of the block definition.
    count("ATTRIB", len(entity.attribs))
    children = entity.virtual_entities(
        skipped_entity_callback=lambda ent, reason: count(
            f"{ent.dxftype()} (in block, not transformable)"
        )
    )
    for child in children:
        yield from _iter_entities(child, skipped, layer_defaults, props, depth + 1)


def _linetype_pattern(doc, name: str, skipped: dict[str, int]) -> tuple[str, list[float]]:
    """Return (description, [total length, dash, gap, ...]) of a linetype."""
    if name not in doc.linetypes:
        return "", list(FALLBACK_PATTERN)
    ltype = doc.linetypes.get(name)
    tags = ltype.pattern_tags.tags
    description = ltype.dxf.get("description", "")
    if any(t.code == 74 and t.value for t in tags):
        # Embedded shapes/text cannot be carried over.
        key = "LINETYPE (complex, replaced by dashes)"
        skipped[key] = skipped.get(key, 0) + 1
        return description, list(FALLBACK_PATTERN)
    total = next((float(t.value) for t in tags if t.code == 40), 0.0)
    return description, [total] + [float(t.value) for t in tags if t.code == 49]


def _write_text(out: _Writer, rec: tuple) -> None:
    """Serialise one TEXT/MTEXT record (see ``text_record`` in pack_cad)."""
    is_mtext, p_idx, s_idx, x, y, h_txt, rot, a, b, c, d_, e_, g, txt = rec
    if is_mtext:
        flags = 1 | (2 if a != 1 else 0) | (4 if b else 0) | (8 if d_ != FLOAT_SCALE else 0)
    else:
        flags = (
            (2 if a else 0)
            | (4 if d_ != FLOAT_SCALE else 0)
            | (8 if e_ else 0)
            | (16 if g else 0)
        )
    out.b(flags)
    out.i(p_idx)
    out.i(s_idx)
    out.i(x)
    out.i(y)
    out.i(h_txt)
    out.i(rot)
    if is_mtext:
        if flags & 2:
            out.b(a)  # attachment point
        if flags & 4:
            out.i(b)  # reference column width
        if flags & 8:
            out.i(d_)  # line spacing factor
    else:
        if flags & 2:
            out.b(a)  # halign | valign << 4
            out.i(b)  # align point, relative to insert
            out.i(c)
        if flags & 4:
            out.i(d_)  # width factor
        if flags & 8:
            out.i(e_)  # oblique angle
        if flags & 16:
            out.b(g)  # backward / upside-down
    out.s(txt)


def _read_text(rd: _Reader, layout, props: list[dict], style_names: list[str]) -> None:
    """Read one TEXT/MTEXT record and add the entity to ``layout``."""
    flags = rd.b()
    attribs = dict(props[rd.i()])
    attribs["style"] = style_names[rd.i()]
    x = rd.i()
    y = rd.i()
    h_txt = rd.i()
    rot = rd.i()
    attribs["insert"] = (x / SCALE, y / SCALE)
    attribs["rotation"] = rot / ANGLE_SCALE
    if flags & 1:
        attribs["char_height"] = h_txt / SCALE
        if flags & 2:
            attribs["attachment_point"] = rd.b()
        if flags & 4:
            attribs["width"] = rd.i() / SCALE
        if flags & 8:
            attribs["line_spacing_factor"] = rd.i() / FLOAT_SCALE
        layout.add_mtext(rd.s(), dxfattribs=attribs)
    else:
        if flags & 2:
            align = rd.b()
            attribs["halign"] = align & 15
            attribs["valign"] = align >> 4
            attribs["align_point"] = ((x + rd.i()) / SCALE, (y + rd.i()) / SCALE)
        if flags & 4:
            attribs["width"] = rd.i() / FLOAT_SCALE
        if flags & 8:
            attribs["oblique"] = rd.i() / ANGLE_SCALE
        if flags & 16:
            attribs["text_generation_flag"] = rd.b()
        layout.add_text(rd.s(), height=h_txt / SCALE, dxfattribs=attribs)


# Primitive kinds inside a dimension's graphics block.
G_LINE, G_SOLID, G_POINT, G_ARC, G_CIRCLE, G_TEXT, G_POLY = range(7)


def _write_graphics(out: _Writer, items: list[tuple], bx: int, by: int) -> None:
    """Serialise dimension graphics; coordinates are relative to (bx, by)."""
    out.i(len(items))
    for item in items:
        kind = item[0]
        out.b(kind)
        if kind == G_TEXT:
            _write_text(out, item[1])
            continue
        out.i(item[1])  # property set
        vals = item[2:]
        if kind == G_POLY:
            closed, width, pts = vals
            out.b(1 if closed else 0)
            out.i(width)
            out.i(len(pts))
            px, py = bx, by
            for x, y, b in pts:
                out.i(x - px)
                out.i(y - py)
                out.i(b)
                px, py = x, y
        elif kind == G_LINE:
            x1, y1, x2, y2 = vals
            for v in (x1 - bx, y1 - by, x2 - x1, y2 - y1):
                out.i(v)
        elif kind == G_SOLID:
            px, py = bx, by
            for k in range(0, 8, 2):
                out.i(vals[k] - px)
                out.i(vals[k + 1] - py)
                px, py = vals[k], vals[k + 1]
        else:  # POINT, ARC, CIRCLE: centre first, then plain values
            out.i(vals[0] - bx)
            out.i(vals[1] - by)
            for v in vals[2:]:
                out.i(v)


def _read_graphics(rd: _Reader, layout, props, style_names, bx: int, by: int) -> None:
    for _ in range(rd.i()):
        kind = rd.b()
        if kind == G_TEXT:
            _read_text(rd, layout, props, style_names)
            continue
        attribs = props[rd.i()]
        if kind == G_POLY:
            closed = bool(rd.b())
            width = rd.i() / SCALE
            pts = []
            px, py = bx, by
            for _ in range(rd.i()):
                px += rd.i()
                py += rd.i()
                pts.append((px / SCALE, py / SCALE, width, width, rd.i() / BULGE_SCALE))
            layout.add_lwpolyline(pts, format="xyseb", close=closed, dxfattribs=attribs)
        elif kind == G_LINE:
            x1 = bx + rd.i()
            y1 = by + rd.i()
            x2 = x1 + rd.i()
            y2 = y1 + rd.i()
            layout.add_line((x1 / SCALE, y1 / SCALE), (x2 / SCALE, y2 / SCALE), dxfattribs=attribs)
        elif kind == G_SOLID:
            pts = []
            px, py = bx, by
            for _ in range(4):
                px += rd.i()
                py += rd.i()
                pts.append((px / SCALE, py / SCALE))
            layout.add_solid(pts, dxfattribs=attribs)
        else:
            cx = (bx + rd.i()) / SCALE
            cy = (by + rd.i()) / SCALE
            if kind == G_POINT:
                layout.add_point((cx, cy), dxfattribs=attribs)
            elif kind == G_CIRCLE:
                layout.add_circle((cx, cy), rd.i() / SCALE, dxfattribs=attribs)
            else:
                r = rd.i() / SCALE
                sa = rd.i() / ANGLE_SCALE
                ea = rd.i() / ANGLE_SCALE
                layout.add_arc((cx, cy), r, sa, ea, dxfattribs=attribs)


def _encode_drawing(
    input_path: str, skipped: dict[str, int], dimensions: bool = True
) -> tuple[bytes, str]:
    """Read a DWG/DXF and return (uncompressed v3 payload, one-line summary)."""

    def skip(name: str) -> None:
        skipped[name] = skipped.get(name, 0) + 1

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        if input_path.lower().endswith(".dwg"):
            dxf_path = dwg_to_temp_dxf(input_path, tmp_dir)
        else:
            dxf_path = input_path

        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()

        # --- lookup tables, filled while scanning -------------------------
        lt_names = list(BASE_LINETYPES)
        lt_map = {n.upper(): i for i, n in enumerate(lt_names)}

        def lt_idx(name: str) -> int:
            key = name.upper()
            if key not in lt_map:
                lt_map[key] = len(lt_names)
                lt_names.append(name)
            return lt_map[key]

        style_names = ["Standard"]
        style_map = {"STANDARD": 0}

        def style_idx(name: str) -> int:
            key = name.upper()
            if key not in style_map:
                style_map[key] = len(style_names)
                style_names.append(name)
            return style_map[key]

        layers = []  # (name, color, linetype idx, lineweight, flags, plot)
        layer_map = {}
        for l in doc.layers:
            layer_map[l.dxf.name.upper()] = len(layers)
            layers.append(
                (
                    l.dxf.name,
                    int(l.dxf.color),
                    lt_idx(l.dxf.get("linetype", "Continuous")),
                    int(l.dxf.get("lineweight", LW_DEFAULT)),
                    int(l.dxf.get("flags", 0)),
                    int(l.dxf.get("plot", 1)),
                )
            )

        def get_layer_idx(name: str) -> int:
            key = name.upper()
            if key not in layer_map:
                layer_map[key] = len(layers)
                layers.append((name, 7, 0, LW_DEFAULT, 0, 1))
            return layer_map[key]

        def layer_defaults(name: str) -> tuple[int, str, int]:
            _, color, lti, lw, _, _ = layers[get_layer_idx(name)]
            return color, lt_names[lti], lw

        props = []
        props_map = {}

        def props_idx(resolved: tuple) -> int:
            layer, color, true_color, linetype, lineweight, ltscale = resolved
            key = (
                get_layer_idx(layer),
                int(color),
                -1 if true_color is None else int(true_color),
                lt_idx(linetype),
                int(lineweight),
                round(ltscale * FLOAT_SCALE),
            )
            if key not in props_map:
                props_map[key] = len(props)
                props.append(key)
            return props_map[key]

        shapes = []
        shape_map = {}
        poly_instances = []
        lines = []
        circles = []
        arcs = []
        texts = []
        dimstyle_names = []
        dimstyle_map = {}
        dims = []

        def text_record(e, flip: bool, p_idx: int) -> tuple:
            d = e.dxf
            if e.dxftype() == "MTEXT":
                return (
                    1,
                    p_idx,
                    style_idx(d.get("style", "Standard")),
                    round(d.insert.x * SCALE),
                    round(d.insert.y * SCALE),
                    round(d.char_height * SCALE),
                    # get_rotation() also honours text_direction, which is
                    # what rotated block references produce.
                    round((e.get_rotation() % 360.0) * ANGLE_SCALE),
                    int(d.get("attachment_point", 1)),
                    round(d.get("width", 0.0) * SCALE),
                    0,
                    round(d.get("line_spacing_factor", 1.0) * FLOAT_SCALE),
                    0,
                    0,
                    e.text,
                )
            sx = -1.0 if flip else 1.0
            ins = (sx * d.insert.x, d.insert.y)
            halign = int(d.get("halign", 0))
            valign = int(d.get("valign", 0))
            if d.hasattr("align_point"):
                ap = (sx * d.align_point.x, d.align_point.y)
            else:
                ap = ins
            rot = d.get("rotation", 0.0)
            oblique = d.get("oblique", 0.0)
            if flip:
                # Mirrored OCS: the same box in WCS is a text rotated by -rot
                # with left/right swapped. Glyphs come out readable instead
                # of mirrored.
                rot, oblique = -rot, -oblique
                if halign in (0, 2) and valign == 0:
                    if halign == 0:
                        halign, ap = 2, ins
                    else:
                        halign, ins = 0, ap
                elif halign in (0, 2):
                    halign = 2 - halign
                elif halign in (3, 5):
                    ins, ap = ap, ins
            x = round(ins[0] * SCALE)
            y = round(ins[1] * SCALE)
            return (
                0,
                p_idx,
                style_idx(d.get("style", "Standard")),
                x,
                y,
                round(d.height * SCALE),
                round((rot % 360.0) * ANGLE_SCALE),
                halign | (valign << 4),
                round(ap[0] * SCALE) - x,
                round(ap[1] * SCALE) - y,
                round(d.get("width", 1.0) * FLOAT_SCALE),
                round(oblique * ANGLE_SCALE),
                int(d.get("text_generation_flag", 0)),
                d.text,
            )

        def dim_graphics(dim) -> list[tuple] | None:
            """The dimension's own graphics (its anonymous *D block), verbatim.

            Kept as drawn by the CAD system, so the displayed value, the text
            position and the arrows come back exactly; None if there is none.
            """
            block = dim.get_geometry_block()
            if block is None:
                return None
            items = []
            for top in block:
                # Properties stay raw: ByBlock refers to the DIMENSION itself.
                for g, _, _ in _iter_entities(top, skipped, layer_defaults):
                    kind = g.dxftype()
                    gflip = False
                    if kind in ("ARC", "CIRCLE", "TEXT", "SOLID", "LWPOLYLINE"):
                        gflip = _ocs_flip(g)
                    if gflip is None or kind not in (
                        "LINE", "SOLID", "POINT", "ARC", "CIRCLE", "TEXT", "MTEXT", "LWPOLYLINE"
                    ):
                        skip(f"{kind} (in dimension graphics)")
                        continue
                    gp = props_idx(_own_props(g))
                    gx = -1.0 if gflip else 1.0
                    q = lambda v: round(v * SCALE)
                    if kind == "LWPOLYLINE":
                        items.append(
                            (
                                G_POLY,
                                gp,
                                bool(g.closed),
                                q(g.dxf.get("const_width", 0.0)),
                                [
                                    (q(gx * p[0]), q(p[1]), round(gx * p[2] * BULGE_SCALE))
                                    for p in g.get_points("xyb")
                                ],
                            )
                        )
                    elif kind == "LINE":
                        items.append(
                            (G_LINE, gp, q(g.dxf.start.x), q(g.dxf.start.y),
                             q(g.dxf.end.x), q(g.dxf.end.y))
                        )
                    elif kind == "SOLID":
                        v = [g.dxf.vtx0, g.dxf.vtx1, g.dxf.vtx2, g.dxf.get("vtx3", g.dxf.vtx2)]
                        items.append(
                            (G_SOLID, gp) + tuple(c for p in v for c in (q(gx * p.x), q(p.y)))
                        )
                    elif kind == "POINT":
                        items.append((G_POINT, gp, q(g.dxf.location.x), q(g.dxf.location.y)))
                    elif kind == "CIRCLE":
                        items.append(
                            (G_CIRCLE, gp, q(gx * g.dxf.center.x), q(g.dxf.center.y),
                             q(g.dxf.radius))
                        )
                    elif kind == "ARC":
                        a0, a1 = g.dxf.start_angle, g.dxf.end_angle
                        if gflip:
                            a0, a1 = (180.0 - a1) % 360.0, (180.0 - a0) % 360.0
                        items.append(
                            (G_ARC, gp, q(gx * g.dxf.center.x), q(g.dxf.center.y),
                             q(g.dxf.radius), round(a0 * ANGLE_SCALE), round(a1 * ANGLE_SCALE))
                        )
                    else:
                        items.append((G_TEXT, text_record(g, bool(gflip), gp)))
            return items

        for top_ent in msp:
            for e, resolved, depth in _iter_entities(top_ent, skipped, layer_defaults):
                etype = e.dxftype()

                # Coordinates of these types live in the OCS; map them to WCS.
                flip = False
                if etype == "POLYLINE" and not (e.is_2d_polyline or e.is_3d_polyline):
                    skip("POLYLINE (mesh)")
                    continue
                if etype in ("LWPOLYLINE", "CIRCLE", "ARC", "TEXT", "DIMENSION") or (
                    etype == "POLYLINE" and e.is_2d_polyline
                ):
                    flip = _ocs_flip(e)
                    if flip is None:
                        skip(f"{etype} (tilted extrusion)")
                        continue
                    if flip and etype == "DIMENSION":
                        skip("DIMENSION (mirrored extrusion)")
                        continue
                if etype == "DIMENSION" and depth:
                    # Its graphics block is not transformed with the INSERT.
                    skip("DIMENSION (inside block)")
                    continue
                sx = -1.0 if flip else 1.0

                if etype not in SUPPORTED_TYPES:
                    skip(etype)
                    continue
                if etype == "DIMENSION" and not dimensions:
                    skip("DIMENSION (excluded by --no-dimensions)")
                    continue

                p_idx = props_idx(resolved)

                if etype in ("LWPOLYLINE", "POLYLINE"):
                    if etype == "LWPOLYLINE":
                        raw_pts = [
                            (sx * float(p[0]), float(p[1]), sx * float(p[2]))
                            for p in e.get_points("xyb")
                        ]
                        closed = bool(e.closed)
                        width = e.dxf.get("const_width", 0.0)
                        if not width and any(p[0] or p[1] for p in e.get_points("se")):
                            skip("LWPOLYLINE per-vertex width (shape kept, width dropped)")
                    else:
                        raw_pts = [
                            (sx * v.dxf.location.x, v.dxf.location.y, sx * v.dxf.bulge)
                            for v in e.vertices
                        ]
                        closed = bool(e.is_closed)
                        width = e.dxf.get("default_start_width", 0.0)
                        if width != e.dxf.get("default_end_width", 0.0):
                            width = 0.0

                    if not raw_pts:
                        continue
                    ox, oy, w, h, norm = _normalize_poly(raw_pts)

                    variants = [
                        (0, norm),
                        (1, tuple((w - x, y, -b) for x, y, b in norm)),
                        (2, tuple((x, h - y, -b) for x, y, b in norm)),
                        (3, tuple((w - x, h - y, b) for x, y, b in norm)),
                    ]
                    matched_flag = None
                    matched_idx = None
                    for flag, vpts in variants:
                        key = (closed, vpts)
                        if key in shape_map:
                            matched_flag = flag
                            matched_idx = shape_map[key]
                            break

                    if matched_idx is None:
                        key = (closed, norm)
                        matched_idx = len(shapes)
                        shape_map[key] = matched_idx
                        shapes.append(key)
                        matched_flag = 0

                    poly_instances.append(
                        (p_idx, matched_idx, matched_flag, ox, oy, round(width * SCALE))
                    )

                elif etype == "LINE":
                    x1 = round(e.dxf.start.x * SCALE)
                    y1 = round(e.dxf.start.y * SCALE)
                    x2 = round(e.dxf.end.x * SCALE)
                    y2 = round(e.dxf.end.y * SCALE)
                    lines.append((p_idx, x1, y1, x2, y2))

                elif etype == "CIRCLE":
                    cx = round(sx * e.dxf.center.x * SCALE)
                    cy = round(e.dxf.center.y * SCALE)
                    r = round(e.dxf.radius * SCALE)
                    circles.append((p_idx, cx, cy, r))

                elif etype == "ARC":
                    cx = round(sx * e.dxf.center.x * SCALE)
                    cy = round(e.dxf.center.y * SCALE)
                    r = round(e.dxf.radius * SCALE)
                    a0 = e.dxf.start_angle
                    a1 = e.dxf.end_angle
                    if flip:
                        # Mirroring about Y reverses the sweep: swap the ends.
                        a0, a1 = (180.0 - a1) % 360.0, (180.0 - a0) % 360.0
                    sa = round(a0 * ANGLE_SCALE)
                    ea = round(a1 * ANGLE_SCALE)
                    arcs.append((p_idx, cx, cy, r, sa, ea))

                elif etype in ("TEXT", "MTEXT"):
                    texts.append(text_record(e, flip, p_idx))

                elif etype == "DIMENSION":
                    d = e.dxf
                    ds_name = d.get("dimstyle", "Standard")
                    if ds_name.upper() not in dimstyle_map:
                        dimstyle_map[ds_name.upper()] = len(dimstyle_names)
                        dimstyle_names.append(ds_name)
                    try:
                        overrides = dict(e.override().dimstyle_attribs)
                    except Exception:
                        overrides = {}
                        skip("DIMENSION style overrides (unreadable)")
                    points = [
                        (i, d.get(name))
                        for i, name in enumerate(DIM_POINTS)
                        if d.hasattr(name)
                    ]
                    values = [
                        (i, float(d.get(name)))
                        for i, name in enumerate(DIM_FLOATS)
                        if d.hasattr(name)
                    ]
                    dims.append(
                        (
                            p_idx,
                            dimstyle_map[ds_name.upper()],
                            int(d.get("dimtype", 0)),
                            int(d.get("attachment_point", 5)),
                            d.get("text", ""),
                            points,
                            values,
                            overrides,
                            float(d.get("actual_measurement", 0.0)),
                            dim_graphics(e),
                        )
                    )

        # --- dimension styles (may reference text styles and linetypes) ----
        dimstyles = []
        for name in dimstyle_names:
            attribs = {}
            if name in doc.dimstyles:
                attribs = {
                    k: v
                    for k, v in doc.dimstyles.get(name).dxfattribs().items()
                    if k not in ("handle", "owner", "name") and not k.endswith("_handle")
                }
            dimstyles.append((name, attribs))
        for attribs in [a for _, a in dimstyles] + [dim[7] for dim in dims]:
            for key in list(attribs):
                if key.endswith("_handle"):
                    del attribs[key]
            if isinstance(attribs.get("dimtxsty"), str):
                style_idx(attribs["dimtxsty"])
            for key in ("dimltype", "dimltex1", "dimltex2"):
                if isinstance(attribs.get(key), str) and attribs[key]:
                    lt_idx(attribs[key])

        # --- serialise -----------------------------------------------------
        out = _Writer()

        # 0. Header variables
        out.i(int(doc.header.get("$INSUNITS", 0)))
        out.i(int(doc.header.get("$MEASUREMENT", 1)))
        out.f(float(doc.header.get("$LTSCALE", 1.0)))
        out.f(float(doc.header.get("$DIMSCALE", 1.0)))

        # 1. Linetypes (beyond Continuous / ByLayer / ByBlock)
        out.i(len(lt_names) - len(BASE_LINETYPES))
        for name in lt_names[len(BASE_LINETYPES) :]:
            description, pattern = _linetype_pattern(doc, name, skipped)
            out.s(name)
            out.s(description)
            out.i(len(pattern))
            for value in pattern:
                out.f(value)

        # 2. Text styles
        out.i(len(style_names))
        for name in style_names:
            sd = doc.styles.get(name).dxf if name in doc.styles else None
            out.s(name)
            out.s(sd.get("font", "txt") if sd else "txt")
            out.s(sd.get("bigfont", "") if sd else "")
            out.f(sd.get("height", 0.0) if sd else 0.0)
            out.f(sd.get("width", 1.0) if sd else 1.0)
            out.f(sd.get("oblique", 0.0) if sd else 0.0)
            out.i(int(sd.get("generation_flags", 0)) if sd else 0)

        # 3. Layers
        out.i(len(layers))
        for name, color, lti, lineweight, flags, plot in layers:
            out.s(name)
            out.i(color)
            out.i(lti)
            out.i(lineweight)
            out.i(flags)
            out.b(plot)

        # 4. Property sets: layer + colour + linetype + lineweight + ltscale
        out.i(len(props))
        for layer_i, color, true_color, lti, lineweight, ltscale in props:
            out.i(layer_i)
            out.i(color)
            out.i(true_color)
            out.i(lti)
            out.i(lineweight)
            out.i(ltscale)

        # 5. Shapes (delta-encoded vertices)
        out.i(len(shapes))
        for closed, norm_pts in shapes:
            out.b(1 if closed else 0)
            out.i(len(norm_pts))
            px, py = 0, 0
            for x, y, b in norm_pts:
                out.i(x - px)
                out.i(y - py)
                out.i(b)
                px, py = x, y

        # 6. Polyline instances (flag bits 0-1: mirror, bit 2: constant width)
        out.i(len(poly_instances))
        for p_idx, s_idx, mflag, ox, oy, width in poly_instances:
            out.i(p_idx)
            out.i(s_idx)
            out.b(mflag | (4 if width else 0))
            out.i(ox)
            out.i(oy)
            if width:
                out.i(width)

        # 7. Lines
        out.i(len(lines))
        for p_idx, x1, y1, x2, y2 in lines:
            out.i(p_idx)
            out.i(x1)
            out.i(y1)
            out.i(x2 - x1)
            out.i(y2 - y1)

        # 8. Circles
        out.i(len(circles))
        for p_idx, cx, cy, r in circles:
            out.i(p_idx)
            out.i(cx)
            out.i(cy)
            out.i(r)

        # 9. Arcs
        out.i(len(arcs))
        for p_idx, cx, cy, r, sa, ea in arcs:
            out.i(p_idx)
            out.i(cx)
            out.i(cy)
            out.i(r)
            out.i(sa)
            out.i(ea)

        # 10. Texts
        out.i(len(texts))
        for rec in texts:
            _write_text(out, rec)

        # 11. Dimension styles
        out.i(len(dimstyles))
        for name, attribs in dimstyles:
            out.s(name)
            out.kv(attribs)

        # 12. Dimensions: definition data plus the original graphics
        out.i(len(dims))
        for (p_idx, ds_idx, dimtype, attachment, text, points, values, overrides,
             measurement, graphics) in dims:
            out.i(p_idx)
            out.i(ds_idx)
            out.i(dimtype)
            out.b(attachment)
            out.s(text)
            out.i(sum(1 << i for i, _ in points))
            bx = by = 0
            for _, pt in points:
                qx = round(pt.x * DIM_SCALE)
                qy = round(pt.y * DIM_SCALE)
                out.i(qx - bx)
                out.i(qy - by)
                if bx == by == 0:
                    bx, by = qx, qy
            out.i(sum(1 << i for i, _ in values))
            for _, value in values:
                out.f(value)
            out.kv(overrides)
            out.f(measurement)
            out.b(0 if graphics is None else 1)
            if graphics is not None:
                _write_graphics(out, graphics, round(bx / (DIM_SCALE / SCALE)),
                                round(by / (DIM_SCALE / SCALE)))

        summary = (
            f"Unique shapes: {len(shapes)} (from {len(poly_instances)} polylines), "
            f"Lines: {len(lines)}, Circles: {len(circles)}, Arcs: {len(arcs)}, "
            f"Texts: {len(texts)}, Dimensions: {len(dims)}"
        )
        return bytes(out.buf), summary


def _write_container(output_path: str, version: int, body: bytes) -> int:
    """LZMA-compress ``body`` and write it with the CADZ header; returns size.

    The file is written next to its destination and renamed into place, so a
    failure never leaves a truncated file behind.
    """
    out_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(out_dir, exist_ok=True)
    compressed = lzma.compress(body, preset=9 | lzma.PRESET_EXTREME)
    crc = zlib.crc32(compressed) & 0xFFFFFFFF
    header = MAGIC + struct.pack("<BI", version, crc)
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".cadz-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(header + compressed)
        os.replace(tmp_path, output_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    return len(header) + len(compressed)


def _read_container(input_path: str) -> tuple[int, bytes]:
    """Check header and CRC of a .cadz file; return (version, decompressed body)."""
    with open(input_path, "rb") as f:
        data = f.read()
    if len(data) < 9 or data[:4] != MAGIC:
        raise ValueError("Invalid CADZ file header")
    version, expected_crc = struct.unpack("<BI", data[4:9])
    if version not in (2, VERSION, ARCHIVE_VERSION):
        raise ValueError(f"Unsupported CADZ version: {version}")
    compressed = data[9:]
    if (zlib.crc32(compressed) & 0xFFFFFFFF) != expected_crc:
        raise ValueError("CADZ CRC32 checksum mismatch (corrupted file)")
    return version, lzma.decompress(compressed)


def is_archive(input_path: str) -> bool:
    """True if the .cadz file is a multi-drawing archive."""
    with open(input_path, "rb") as f:
        head = f.read(5)
    return len(head) == 5 and head[:4] == MAGIC and head[4] == ARCHIVE_VERSION


def pack_cad(
    input_path: str,
    output_path: str,
    quiet: bool = False,
    skipped: dict[str, int] | None = None,
    dimensions: bool = True,
) -> tuple[int, int]:
    """Extract geometry from DWG/DXF and write compressed .cadz file.

    Entities that are not stored are counted per type into ``skipped`` when a
    dict is passed, and listed on stdout unless ``quiet`` is set. With
    ``dimensions=False`` DIMENSION entities are left out for a smaller file.
    """
    if skipped is None:
        skipped = {}
    payload, summary = _encode_drawing(input_path, skipped, dimensions)
    out_size = _write_container(output_path, VERSION, payload)
    in_size = os.path.getsize(input_path)
    if not quiet:
        print(
            f"Packed {input_path} -> {output_path}\n"
            f"  {summary}\n"
            f"  Input: {in_size} bytes -> CADZ: {out_size} bytes"
        )
        if skipped:
            print(
                f"  WARNING: {sum(skipped.values())} entities NOT stored: "
                f"{format_skipped(skipped)}"
            )
    return in_size, out_size


# AutoCAD leaves DIMSTYLE variables that hold its own default out of the DXF
# file. ezdxf would fill those gaps with different defaults (e.g. a comma as
# decimal separator), so the gaps are closed with AutoCAD's values instead.
ACAD_DIMSTYLE_DEFAULTS = {
    "dimdsep": 46,  # "."
    "dimaltd": 2,
    "dimalttd": 2,
    "dimfxl": 1.0,
    "dimadec": 0,
}
DIM_ARROW_KEYS = ("dimblk", "dimblk1", "dimblk2", "dimldrblk")


def _prepare_dim_attribs(doc, attribs: dict) -> dict:
    """Make sure the arrow blocks named by DIMSTYLE attributes exist."""
    for key in DIM_ARROW_KEYS:
        name = attribs.get(key)
        if not name:
            continue
        if ARROWS.is_acad_arrow(name) or ARROWS.is_ezdxf_arrow(name):
            ARROWS.create_block(doc.blocks, name)
        elif name not in doc.blocks:
            del attribs[key]  # user-defined arrow block: not stored
    return attribs


def _export_dim_prefix_suffix() -> None:
    """ezdxf (<= 1.4) omits DIMPOST/DIMAPOST when writing R2007+ files."""
    export_map = getattr(_ezdxf_dimstyle, "EXPORT_MAP_R2007", None)
    if isinstance(export_map, list) and "flags" in export_map:
        for name in ("dimapost", "dimpost"):
            if name not in export_map:
                export_map.insert(export_map.index("flags") + 1, name)


# Applied once at import, so that every DXF written through this module's
# ezdxf (including drawings saved by the caller) carries the two values.
_export_dim_prefix_suffix()


def _decode_v3(payload: bytes, doc, msp) -> int:
    """Rebuild a document from a version 3 payload.

    Returns the number of dimensions whose graphics could not be rendered.
    """
    rd = _Reader(payload)

    # 0. Header variables
    doc.header["$INSUNITS"] = rd.i()
    doc.header["$MEASUREMENT"] = rd.i()
    doc.header["$LTSCALE"] = rd.f()
    doc.header["$DIMSCALE"] = rd.f()

    # 1. Linetypes
    lt_names = list(BASE_LINETYPES)
    for _ in range(rd.i()):
        name = rd.s()
        description = rd.s()
        pattern = [rd.f() for _ in range(rd.i())]
        lt_names.append(name)
        if name not in doc.linetypes:
            if len(pattern) < 2:
                pattern = [0.0]
            doc.linetypes.add(name, pattern=pattern, description=description)

    # 2. Text styles
    style_names = []
    for _ in range(rd.i()):
        name = rd.s()
        attribs = {
            "font": rd.s(),
            "bigfont": rd.s(),
            "height": rd.f(),
            "width": rd.f(),
            "oblique": rd.f(),
            "generation_flags": rd.i(),
        }
        style_names.append(name)
        if name in doc.styles:
            doc.styles.get(name).dxf.update(attribs)
        else:
            font = attribs.pop("font")
            doc.styles.add(name, font=font, dxfattribs=attribs)

    # 3. Layers
    layer_names = []
    for _ in range(rd.i()):
        name = rd.s()
        color = rd.i()
        linetype = lt_names[rd.i()]
        lineweight = rd.i()
        flags = rd.i()
        plot = rd.b()
        layer_names.append(name)
        layer = doc.layers.get(name) if name in doc.layers else doc.layers.add(name)
        layer.dxf.color = color if color != 0 else 7  # negative = layer is off
        layer.dxf.linetype = linetype
        layer.dxf.lineweight = lineweight
        layer.dxf.flags = flags
        layer.dxf.plot = plot

    # 4. Property sets
    props = []
    for _ in range(rd.i()):
        attribs = {"layer": layer_names[rd.i()]}
        color = rd.i()
        true_color = rd.i()
        linetype = lt_names[rd.i()]
        lineweight = rd.i()
        ltscale = rd.i()
        if color != BYLAYER:
            attribs["color"] = color
        if true_color >= 0:
            attribs["true_color"] = true_color
        if linetype.upper() != "BYLAYER":
            attribs["linetype"] = linetype
        if lineweight != LW_BYLAYER:
            attribs["lineweight"] = lineweight
        if ltscale != FLOAT_SCALE:
            attribs["ltscale"] = ltscale / FLOAT_SCALE
        props.append(attribs)

    # 5. Shapes
    shapes = []
    for _ in range(rd.i()):
        closed = bool(rd.b())
        pts = []
        px, py = 0, 0
        max_x, max_y = 0, 0
        for _ in range(rd.i()):
            px += rd.i()
            py += rd.i()
            max_x = max(max_x, px)
            max_y = max(max_y, py)
            pts.append((px, py, rd.i()))
        shapes.append((closed, max_x, max_y, pts))

    # 6. Polyline instances
    for _ in range(rd.i()):
        attribs = dict(props[rd.i()])
        closed, w, h, pts = shapes[rd.i()]
        mflag = rd.b()
        ox = rd.i()
        oy = rd.i()
        if mflag & 4:
            attribs["const_width"] = rd.i() / SCALE
        mx = bool(mflag & 1)
        my = bool(mflag & 2)
        b_sign = -1.0 if (mx ^ my) else 1.0
        world_pts = [
            (
                (ox + (w - x if mx else x)) / SCALE,
                (oy + (h - y if my else y)) / SCALE,
                0.0,
                0.0,
                (b / BULGE_SCALE) * b_sign,
            )
            for x, y, b in pts
        ]
        msp.add_lwpolyline(world_pts, format="xyseb", close=closed, dxfattribs=attribs)

    # 7. Lines
    for _ in range(rd.i()):
        attribs = props[rd.i()]
        x1 = rd.i()
        y1 = rd.i()
        dx = rd.i()
        dy = rd.i()
        msp.add_line(
            (x1 / SCALE, y1 / SCALE),
            ((x1 + dx) / SCALE, (y1 + dy) / SCALE),
            dxfattribs=attribs,
        )

    # 8. Circles
    for _ in range(rd.i()):
        attribs = props[rd.i()]
        cx = rd.i()
        cy = rd.i()
        r = rd.i()
        msp.add_circle((cx / SCALE, cy / SCALE), r / SCALE, dxfattribs=attribs)

    # 9. Arcs
    for _ in range(rd.i()):
        attribs = props[rd.i()]
        cx = rd.i()
        cy = rd.i()
        r = rd.i()
        sa = rd.i()
        ea = rd.i()
        msp.add_arc(
            (cx / SCALE, cy / SCALE),
            r / SCALE,
            sa / ANGLE_SCALE,
            ea / ANGLE_SCALE,
            dxfattribs=attribs,
        )

    # 10. Texts
    for _ in range(rd.i()):
        _read_text(rd, msp, props, style_names)

    # 11. Dimension styles
    dimstyle_names = []
    for _ in range(rd.i()):
        name = rd.s()
        attribs = _prepare_dim_attribs(doc, rd.kv())
        for key, value in ACAD_DIMSTYLE_DEFAULTS.items():
            attribs.setdefault(key, value)
        dimstyle_names.append(name)
        if name in doc.dimstyles:
            doc.dimstyles.get(name).dxf.update(attribs)
        else:
            doc.dimstyles.new(name, dxfattribs=attribs)

    # 12. Dimensions
    failed = 0
    for _ in range(rd.i()):
        attribs = dict(props[rd.i()])
        attribs["dimstyle"] = dimstyle_names[rd.i()]
        attribs["dimtype"] = rd.i()
        attribs["attachment_point"] = rd.b()
        attribs["text"] = rd.s()
        mask = rd.i()
        bx = by = 0
        first = True
        for i, name in enumerate(DIM_POINTS):
            if mask & (1 << i):
                qx = bx + rd.i()
                qy = by + rd.i()
                if first:
                    bx, by, first = qx, qy, False
                attribs[name] = (qx / DIM_SCALE, qy / DIM_SCALE)
        mask = rd.i()
        for i, name in enumerate(DIM_FLOATS):
            if mask & (1 << i):
                attribs[name] = rd.f()
        overrides = _prepare_dim_attribs(doc, rd.kv())
        attribs["actual_measurement"] = rd.f()
        has_graphics = rd.b()

        block = None
        if has_graphics:
            block = doc.blocks.new_anonymous_block(type_char="D")
            _read_graphics(
                rd, block, props, style_names,
                round(bx / (DIM_SCALE / SCALE)), round(by / (DIM_SCALE / SCALE)),
            )

        dim = msp.new_entity("DIMENSION", dxfattribs=attribs)
        try:
            style = DimStyleOverride(dim, override=overrides)
            if block is not None:
                dim.dxf.geometry = block.name
                style.commit()
            else:
                # No stored graphics: let ezdxf draw them (approximation).
                if attribs["dimtype"] & 128 and "text_midpoint" in attribs:
                    style.user_location_override(attribs["text_midpoint"])
                style.render()
        except (ezdxf.DXFError, KeyError, ValueError, TypeError):
            # AutoCAD rejects a DIMENSION without its graphics block.
            msp.delete_entity(dim)
            if block is not None:
                doc.blocks.delete_block(block.name, safe=False)
            failed += 1
    return failed


def _build_doc(version: int, payload: bytes):
    """Rebuild a drawing from a payload; returns (document, failed dimensions)."""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    failed_dims = 0
    if version == 2:
        _decode_v2(payload, doc, msp)
    elif version == VERSION:
        failed_dims = _decode_v3(payload, doc, msp)
    else:
        raise ValueError(f"Unsupported CADZ drawing version: {version}")
    return doc, failed_dims


def _save_doc(doc, output_path: str) -> None:
    """Write the document as DXF, or as DWG when the path ends in .dwg."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    if output_path.lower().endswith(".dwg"):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
            tmp_dxf = os.path.join(tmp_dir, "out.dxf")
            doc.saveas(tmp_dxf)
            dxf_to_dwg(tmp_dxf, output_path)
    else:
        doc.saveas(output_path)


def unpack_cad(input_path: str, output_path: str, quiet: bool = False) -> int:
    """Decompress a single-drawing .cadz file back into DXF or DWG."""
    version, payload = _read_container(input_path)
    if version == ARCHIVE_VERSION:
        raise ValueError(
            f"{input_path} is an archive of several drawings; "
            f"use unpack_archive() or give an output directory"
        )
    doc, failed_dims = _build_doc(version, payload)
    _save_doc(doc, output_path)

    if failed_dims:
        print(
            f"WARNING: {failed_dims} dimensions in {input_path} could not be "
            f"rendered and were left out",
            file=sys.stderr,
        )
    count = len(doc.modelspace())
    if not quiet:
        print(f"Unpacked {input_path} -> {output_path} ({count} entities)")
    return count


def _safe_entry_name(name: str) -> str:
    """Validate an archive entry name read from a file.

    Names are relative, "/"-separated paths. Anything that could leave the
    output directory (absolute paths, drive letters, "..") is rejected.
    """
    parts = name.split("/")
    if (
        not name
        or "\\" in name
        or ":" in name
        or any(p in ("", ".", "..") for p in parts)
    ):
        raise ValueError(f"Unsafe entry name in archive: {name!r}")
    return name


def _entry_names(files: list[str]) -> list[str]:
    """Entry names for absolute file paths: relative to their common folder."""
    try:
        base = os.path.commonpath([os.path.dirname(f) for f in files])
        names = [os.path.relpath(f, base).replace(os.sep, "/") for f in files]
    except ValueError:  # e.g. files on different drives
        names = [os.path.basename(f) for f in files]
    taken: set[str] = set()
    unique = []
    for name in names:
        stem, ext = os.path.splitext(name)
        candidate, n = name, 2
        while candidate.lower() in taken:
            candidate = f"{stem}_{n}{ext}"
            n += 1
        taken.add(candidate.lower())
        unique.append(candidate)
    return unique


def _read_archive(input_path: str) -> list[tuple[str, int, int, bytes]]:
    """Entries of an archive: (name, original size, payload version, payload)."""
    version, body = _read_container(input_path)
    if version != ARCHIVE_VERSION:
        raise ValueError(f"{input_path} is a single drawing, not an archive")
    rd = _Reader(body)
    meta = []
    for _ in range(rd.i()):
        name = _safe_entry_name(rd.s())
        orig_size = rd.i()
        payload_version = rd.b()
        length = rd.i()
        meta.append((name, orig_size, payload_version, length))
    entries = []
    pos = rd.pos
    for name, orig_size, payload_version, length in meta:
        if length < 0 or pos + length > len(body):
            raise ValueError("Corrupted CADZ archive (entry exceeds file)")
        entries.append((name, orig_size, payload_version, body[pos : pos + length]))
        pos += length
    return entries


def pack_archive(
    inputs: list[str] | list[tuple[str, str]],
    output_path: str,
    quiet: bool = False,
    dimensions: bool = True,
    skipped: dict[str, int] | None = None,
) -> tuple[int, int]:
    """Pack several DWG/DXF drawings into ONE .cadz archive.

    ``inputs`` is a list of file paths, or of (file path, entry name) pairs.
    All drawings share a single compression stream, so repeated content
    (identical parts, layer tables, styles) is stored once. If any drawing
    fails, the error is raised and no archive is written.

    Returns (total input size, archive size). Skipped entities of all
    drawings are summed into ``skipped`` when a dict is passed.
    """
    if not inputs:
        raise ValueError("No input drawings given")
    if isinstance(inputs[0], str):
        seen: set[str] = set()
        files = []
        for path in inputs:
            full = os.path.abspath(path)
            if os.path.normcase(full) not in seen:  # same file listed twice
                seen.add(os.path.normcase(full))
                files.append(full)
        pairs = list(zip(files, _entry_names(files)))
    else:
        pairs = [(os.path.abspath(p), n.replace("\\", "/")) for p, n in inputs]
    names = [_safe_entry_name(name) for _, name in pairs]
    if len({n.lower() for n in names}) != len(names):
        raise ValueError("Duplicate entry names in archive")
    if skipped is None:
        skipped = {}

    head = _Writer()
    head.i(len(pairs))
    payloads = []
    total_in = 0
    for path, name in pairs:
        own_skipped: dict[str, int] = {}
        try:
            payload, _ = _encode_drawing(path, own_skipped, dimensions)
        except Exception as exc:
            raise RuntimeError(f"{name}: {exc}") from exc
        size = os.path.getsize(path)
        total_in += size
        head.s(name)
        head.i(size)
        head.b(VERSION)
        head.i(len(payload))
        payloads.append(payload)
        for key, cnt in own_skipped.items():
            skipped[key] = skipped.get(key, 0) + cnt
        if not quiet:
            print(f"[OK] {name} ({size:,} B)")
            if own_skipped:
                print(
                    f"     WARNING: {sum(own_skipped.values())} entities NOT stored: "
                    f"{format_skipped(own_skipped)}"
                )

    out_size = _write_container(
        output_path, ARCHIVE_VERSION, bytes(head.buf) + b"".join(payloads)
    )
    if not quiet:
        pct = (1.0 - out_size / total_in) * 100.0 if total_in else 0.0
        print(
            f"Archived {len(pairs)} drawings -> {output_path}\n"
            f"  Total size: {total_in:,} B -> {out_size:,} B (-{pct:.1f}%)"
        )
        if skipped:
            print(
                f"  WARNING: {sum(skipped.values())} entities NOT stored: "
                f"{format_skipped(skipped)}"
            )
    return total_in, out_size


def list_archive(input_path: str) -> list[tuple[str, int, int]]:
    """Return (entry name, original file size, stored payload size) per drawing."""
    return [(n, size, len(p)) for n, size, _, p in _read_archive(input_path)]


def unpack_archive(
    input_path: str,
    output_dir: str,
    out_fmt: str = "dxf",
    only: list[str] | None = None,
    quiet: bool = False,
    flat: bool = False,
) -> int:
    """Extract the drawings of an archive into ``output_dir`` as DXF or DWG.

    With ``flat=True`` every drawing lands directly in ``output_dir`` without
    sub-folders; entries that share a file name get their folder as a prefix
    (``d1/part.dxf`` -> ``d1_part.dxf``).

    ``only`` restricts extraction to entries matching any of the given
    patterns (case-insensitive wildcards, e.g. ``"sub/*"`` or ``"part1.dwg"``;
    a pattern without "/" also matches the file name in any folder).
    Returns the number of drawings written.
    """
    entries = _read_archive(input_path)
    if only:
        patterns = [p.replace("\\", "/").lower() for p in only]
        def wanted(name: str) -> bool:
            name = name.lower()
            base = name.rsplit("/", 1)[-1]
            # A pattern without "/" also matches the bare file name.
            return any(
                fnmatch.fnmatchcase(name, p) or ("/" not in p and fnmatch.fnmatchcase(base, p))
                for p in patterns
            )

        entries = [e for e in entries if wanted(e[0])]
        if not entries:
            raise ValueError(f"No entry in {input_path} matches {only}")
    targets = [e[0] for e in entries]
    if flat:
        bases = [name.rsplit("/", 1)[-1] for name in targets]
        clash = {b.lower() for b in bases if [x.lower() for x in bases].count(b.lower()) > 1}
        targets = [
            name.replace("/", "_") if base.lower() in clash else base
            for name, base in zip(targets, bases)
        ]
    planned = _plan_outputs([(t, t) for t in targets], f".{out_fmt}")
    for (name, _, version, payload), (_, _, out_rel) in zip(entries, planned):
        doc, failed_dims = _build_doc(version, payload)
        target = os.path.join(output_dir, *out_rel.replace("\\", "/").split("/"))
        _save_doc(doc, target)
        if failed_dims:
            print(
                f"WARNING: {failed_dims} dimensions in {name} could not be "
                f"rendered and were left out",
                file=sys.stderr,
            )
        if not quiet:
            print(f"[OK] {name} -> {out_rel} ({len(doc.modelspace())} entities)")
    if not quiet:
        print(f"Extracted {len(entries)} drawings from {input_path} -> {output_dir}")
    return len(entries)


def _decode_v2(payload: bytes, doc, msp) -> None:
    """Rebuild a document from a legacy version 2 payload (geometry only)."""
    pos = 0

    # 1. Layers
    n_layers, pos = decode_varint(payload, pos)
    layer_names = []
    for _ in range(n_layers):
        nlen, pos = decode_varint(payload, pos)
        name = payload[pos : pos + nlen].decode("utf-8")
        pos += nlen
        color, pos = decode_varint(payload, pos)
        llen, pos = decode_varint(payload, pos)
        ltype = payload[pos : pos + llen].decode("utf-8")
        pos += llen
        layer_names.append(name)
        if ltype != "Continuous" and ltype not in doc.linetypes:
            doc.linetypes.add(ltype, pattern=[1.0, 0.5, -0.25, 0.0, -0.25])
        if name not in doc.layers:
            aci = abs(color) if color != 0 else 7
            layer_obj = doc.layers.add(name, color=aci, linetype=ltype)
            if color < 0:
                layer_obj.off()

    # 2. Shapes
    n_shapes, pos = decode_varint(payload, pos)
    shapes = []
    for _ in range(n_shapes):
        closed = bool(payload[pos])
        pos += 1
        n_pts, pos = decode_varint(payload, pos)
        pts = []
        px, py = 0, 0
        max_x, max_y = 0, 0
        for _ in range(n_pts):
            dx, pos = decode_varint(payload, pos)
            dy, pos = decode_varint(payload, pos)
            b, pos = decode_varint(payload, pos)
            px += dx
            py += dy
            max_x = max(max_x, px)
            max_y = max(max_y, py)
            pts.append((px, py, b))
        shapes.append((closed, max_x, max_y, pts))

    # 3. Polyline instances
    n_inst, pos = decode_varint(payload, pos)
    for _ in range(n_inst):
        l_idx, pos = decode_varint(payload, pos)
        s_idx, pos = decode_varint(payload, pos)
        mflag = payload[pos]
        pos += 1
        ox, pos = decode_varint(payload, pos)
        oy, pos = decode_varint(payload, pos)

        closed, w, h, pts = shapes[s_idx]
        mx = bool(mflag & 1)
        my = bool(mflag & 2)
        b_sign = -1.0 if (mx ^ my) else 1.0
        world_pts = [
            (
                (ox + (w - x if mx else x)) / SCALE,
                (oy + (h - y if my else y)) / SCALE,
                0.0,
                0.0,
                (b / BULGE_SCALE) * b_sign,
            )
            for x, y, b in pts
        ]
        msp.add_lwpolyline(
            world_pts, format="xyseb", close=closed, dxfattribs={"layer": layer_names[l_idx]}
        )

    # 4. Lines
    n_lines, pos = decode_varint(payload, pos)
    for _ in range(n_lines):
        l_idx, pos = decode_varint(payload, pos)
        x1, pos = decode_varint(payload, pos)
        y1, pos = decode_varint(payload, pos)
        dx, pos = decode_varint(payload, pos)
        dy, pos = decode_varint(payload, pos)
        msp.add_line(
            (x1 / SCALE, y1 / SCALE),
            ((x1 + dx) / SCALE, (y1 + dy) / SCALE),
            dxfattribs={"layer": layer_names[l_idx]},
        )

    # 5. Circles
    n_circles, pos = decode_varint(payload, pos)
    for _ in range(n_circles):
        l_idx, pos = decode_varint(payload, pos)
        cx, pos = decode_varint(payload, pos)
        cy, pos = decode_varint(payload, pos)
        r, pos = decode_varint(payload, pos)
        msp.add_circle(
            (cx / SCALE, cy / SCALE),
            r / SCALE,
            dxfattribs={"layer": layer_names[l_idx]},
        )

    # 6. Arcs
    n_arcs, pos = decode_varint(payload, pos)
    for _ in range(n_arcs):
        l_idx, pos = decode_varint(payload, pos)
        cx, pos = decode_varint(payload, pos)
        cy, pos = decode_varint(payload, pos)
        r, pos = decode_varint(payload, pos)
        sa, pos = decode_varint(payload, pos)
        ea, pos = decode_varint(payload, pos)
        msp.add_arc(
            (cx / SCALE, cy / SCALE),
            r / SCALE,
            sa / ANGLE_SCALE,
            ea / ANGLE_SCALE,
            dxfattribs={"layer": layer_names[l_idx]},
        )

    # 7. Texts
    n_texts, pos = decode_varint(payload, pos)
    for _ in range(n_texts):
        text_flags = payload[pos]
        is_mtext = bool(text_flags & 1)
        right_aligned = bool(text_flags & 2)
        pos += 1
        l_idx, pos = decode_varint(payload, pos)
        x, pos = decode_varint(payload, pos)
        y, pos = decode_varint(payload, pos)
        h_txt, pos = decode_varint(payload, pos)
        rot, pos = decode_varint(payload, pos)
        tlen, pos = decode_varint(payload, pos)
        txt = payload[pos : pos + tlen].decode("utf-8")
        pos += tlen
        if is_mtext:
            msp.add_mtext(
                txt,
                dxfattribs={
                    "layer": layer_names[l_idx],
                    "insert": (x / SCALE, y / SCALE),
                    "char_height": h_txt / SCALE,
                    "rotation": rot / ANGLE_SCALE,
                },
            )
        else:
            text = msp.add_text(
                txt,
                height=h_txt / SCALE,
                dxfattribs={
                    "layer": layer_names[l_idx],
                    "insert": (x / SCALE, y / SCALE),
                    "rotation": rot / ANGLE_SCALE,
                },
            )
            if right_aligned:
                text.set_placement(
                    (x / SCALE, y / SCALE), align=TextEntityAlignment.RIGHT
                )


def _collect_inputs(source: str, exts: tuple[str, ...], recursive: bool) -> list[tuple[str, str]]:
    """Collect (input_file, relative_path) pairs from a directory or glob pattern."""
    results = []
    if os.path.isdir(source):
        base = os.path.abspath(source)
        if recursive:
            for root, _, files in os.walk(base):
                for fn in sorted(files):
                    if fn.lower().endswith(exts):
                        full = os.path.join(root, fn)
                        results.append((full, os.path.relpath(full, base)))
        else:
            for fn in sorted(os.listdir(base)):
                full = os.path.join(base, fn)
                if os.path.isfile(full) and fn.lower().endswith(exts):
                    results.append((full, fn))
    elif _has_magic(source):
        # Keep sub-folders below the fixed part of the pattern, so that
        # "dir/**/*.dxf" does not flatten same-named files onto each other.
        base = source
        while glob.has_magic(base):
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent
        base = os.path.abspath(base or ".")
        for full in sorted(glob.glob(source, recursive=recursive)):
            if os.path.isfile(full) and full.lower().endswith(exts):
                full = os.path.abspath(full)
                results.append((full, os.path.relpath(full, base)))
    return results


def _plan_outputs(
    items: list[tuple[str, str]], out_ext: str
) -> list[tuple[str, str, str]]:
    """Assign a unique output path to every input: (input, rel, output_rel).

    Inputs that would map to the same output (e.g. a.dwg and a.dxf in one
    folder) get the source extension appended to the stem instead of silently
    overwriting each other.
    """
    stems = [os.path.splitext(rel)[0] for _, rel in items]
    counts: dict[str, int] = {}
    for stem in stems:
        k = os.path.normcase(os.path.normpath(stem))
        counts[k] = counts.get(k, 0) + 1

    taken: set[str] = set()
    planned = []
    for (full_in, rel), stem in zip(items, stems):
        if counts[os.path.normcase(os.path.normpath(stem))] > 1:
            stem = f"{stem}_{os.path.splitext(rel)[1].lstrip('.').lower()}"
        candidate = stem + out_ext
        n = 2
        while os.path.normcase(os.path.normpath(candidate)) in taken:
            candidate = f"{stem}_{n}{out_ext}"
            n += 1
        taken.add(os.path.normcase(os.path.normpath(candidate)))
        planned.append((full_in, rel, candidate))
    return planned


def _has_magic(source: str) -> bool:
    return any(ch in source for ch in ("*", "?", "["))


def _gather_files(sources: list[str], exts: tuple[str, ...], recursive: bool) -> list[str]:
    """Expand files, folders and glob patterns into a de-duplicated file list."""
    files: list[str] = []
    seen: set[str] = set()
    for source in sources:
        if os.path.isdir(source) or _has_magic(source):
            found = [full for full, _ in _collect_inputs(source, exts, recursive)]
            if not found:
                raise FileNotFoundError(f"No matching files found for: {source}")
        elif os.path.isfile(source):
            found = [os.path.abspath(source)]
        else:
            raise FileNotFoundError(f"Input not found: {source}")
        for full in found:
            key = os.path.normcase(full)
            if key not in seen:
                seen.add(key)
                files.append(full)
    return files


def _read_list_file(path: str) -> list[str]:
    """Read one path per line; blank lines and lines starting with # are skipped.

    Handles UTF-8 (with or without BOM) and the UTF-16 that Windows PowerShell
    writes with ``>``.
    """
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    lines = []
    for line in text.splitlines():
        line = line.strip().strip('"').strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _run_batch(
    mode: str,
    source: str | list[str],
    output_dir: str,
    recursive: bool,
    out_fmt: str,
    dimensions: bool = True,
) -> int:
    """Run batch pack or unpack: one output per input, into ``output_dir``.

    ``source`` is a directory, a glob pattern, or a list of files, directories
    and patterns.
    """
    exts = (".dwg", ".dxf") if mode == "pack" else (".cadz",)
    if isinstance(source, str):
        items = _collect_inputs(source, exts, recursive)
    else:
        try:
            files = _gather_files(source, exts, recursive)
        except FileNotFoundError as exc:
            print(exc)
            return 1
        items = [(f, n.replace("/", os.sep)) for f, n in zip(files, _entry_names(files))]
    if not items:
        print(f"No matching files found for: {source}")
        return 1

    ok = 0
    errors = []
    total_in = 0
    total_out = 0
    total_skipped: dict[str, int] = {}
    files_with_skips = 0

    out_ext = ".cadz" if mode == "pack" else f".{out_fmt}"
    for full_in, rel, out_rel in _plan_outputs(items, out_ext):
        full_out = os.path.join(output_dir, out_rel)
        try:
            if mode == "pack":
                skipped: dict[str, int] = {}
                in_sz, out_sz = pack_cad(
                    full_in, full_out, quiet=True, skipped=skipped, dimensions=dimensions
                )
                total_in += in_sz
                total_out += out_sz
                pct = (1.0 - out_sz / in_sz) * 100.0 if in_sz else 0.0
                print(f"[OK] {rel} -> {out_rel} ({in_sz} B -> {out_sz} B, -{pct:.1f}%)")
                if skipped:
                    files_with_skips += 1
                    for name, cnt in skipped.items():
                        total_skipped[name] = total_skipped.get(name, 0) + cnt
                    print(
                        f"     WARNING: {sum(skipped.values())} entities NOT stored: "
                        f"{format_skipped(skipped)}"
                    )
            elif is_archive(full_in):
                # An archive becomes a folder named after it.
                sub_dir = os.path.splitext(full_out)[0]
                cnt = unpack_archive(full_in, sub_dir, out_fmt, quiet=True)
                print(f"[OK] {rel} -> {os.path.splitext(out_rel)[0]}{os.sep} ({cnt} drawings)")
            else:
                cnt = unpack_cad(full_in, full_out, quiet=True)
                print(f"[OK] {rel} -> {out_rel} ({cnt} entities)")
            ok += 1
        except Exception as exc:
            errors.append((rel, str(exc)))
            print(f"[ERR] {rel}: {exc}", file=sys.stderr)

    print(f"\nBatch {mode} complete: {ok}/{len(items)} succeeded.")
    if mode == "pack" and total_in > 0:
        pct = (1.0 - total_out / total_in) * 100.0
        print(f"Total size: {total_in:,} B -> {total_out:,} B (-{pct:.1f}%)")
    if total_skipped:
        print(
            f"WARNING: {sum(total_skipped.values())} entities in {files_with_skips} "
            f"file(s) were NOT stored: {format_skipped(total_skipped)}"
        )
    if errors:
        print(f"Failed ({len(errors)}):", file=sys.stderr)
        for rel, msg in errors:
            print(f"  - {rel}: {msg}", file=sys.stderr)
        return 1
    return 0


def _run_list(paths: list[str]) -> int:
    """Print the contents of .cadz files."""
    for path in paths:
        if not is_archive(path):
            version, payload = _read_container(path)
            print(f"{path}: single drawing (format v{version}, {len(payload):,} B unpacked)")
            continue
        entries = list_archive(path)
        print(f"{path}: archive with {len(entries)} drawings, {os.path.getsize(path):,} B")
        for name, orig_size, payload_size in entries:
            print(f"  {orig_size:>12,} B  {name}")
        print(f"  {sum(e[1] for e in entries):>12,} B  total original size")
    return 0


def main(argv: list[str] | None = None) -> int:
    global CONVERTER_MEMORY_LIMIT_MB, CONVERTER_TIMEOUT_S
    parser = argparse.ArgumentParser(
        description="CADZ - 2D CAD (DWG/DXF) geometry extractor and compressor",
        epilog=(
            "examples:  pack in.dwg out.cadz  |  pack a.dwg b.dxf ./folder all.cadz --archive"
            "  |  unpack all.cadz ./restored  |  list all.cadz"
        ),
    )
    parser.add_argument("mode", choices=["pack", "unpack", "list"], help="Operation mode")
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="Inputs (files, directories or glob patterns) followed by the "
        "output file or directory; for 'list': the .cadz files to show",
    )
    parser.add_argument(
        "-r", "--recursive", action="store_true", help="Scan subdirectories recursively"
    )
    parser.add_argument(
        "-a",
        "--archive",
        action="store_true",
        help="pack: put ALL inputs into one .cadz archive (the output file)",
    )
    parser.add_argument(
        "--files-from",
        metavar="LIST",
        help="Read additional inputs from a text file, one path per line",
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="PATTERN",
        help="unpack: extract only matching archive entries (repeatable)",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="unpack: put all drawings of an archive directly into the output "
        "folder, without sub-folders",
    )
    parser.add_argument(
        "--format",
        choices=["dxf", "dwg"],
        default="dxf",
        help="Target format for batch/archive unpack (default: dxf)",
    )
    parser.add_argument(
        "--no-dimensions",
        action="store_true",
        help="pack: leave DIMENSION entities out (smaller file)",
    )
    parser.add_argument(
        "--max-memory",
        type=float,
        metavar="MB",
        help=f"stop the DWG converter above this much memory (default {CONVERTER_MEMORY_LIMIT_MB}, 0 = no limit)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=f"stop the DWG converter after this long per drawing (default {CONVERTER_TIMEOUT_S}, 0 = no limit)",
    )
    args = parser.parse_args(argv)
    dimensions = not args.no_dimensions
    for value, name in ((args.max_memory, "--max-memory"), (args.timeout, "--timeout")):
        if value is not None and value < 0:
            parser.error(f"{name} must not be negative")
    if args.max_memory is not None:
        CONVERTER_MEMORY_LIMIT_MB = args.max_memory
        os.environ.pop("CADZ_MAX_MEMORY_MB", None)
    if args.timeout is not None:
        CONVERTER_TIMEOUT_S = args.timeout
        os.environ.pop("CADZ_TIMEOUT", None)

    extra = _read_list_file(args.files_from) if args.files_from else []
    if args.mode == "list":
        if not args.paths + extra:
            parser.error("list needs at least one .cadz file")
        return _run_list(args.paths + extra)

    if not args.paths:
        parser.error("an output path is required")
    inputs = args.paths[:-1] + extra
    output = args.paths[-1]
    if not inputs:
        parser.error("at least one input is required")

    if args.archive:
        if args.mode != "pack":
            parser.error("--archive is only valid with pack")
        if os.path.isdir(output) or output.endswith(("/", "\\")):
            parser.error("with --archive the output must be a file, e.g. all.cadz")
        try:
            files = _gather_files(inputs, (".dwg", ".dxf"), args.recursive)
            pack_archive(files, output, dimensions=dimensions)
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            print(f"[ERR] {exc}\nNo archive was written.", file=sys.stderr)
            return 1
        return 0

    single = inputs[0]
    if len(inputs) > 1:
        return _run_batch(args.mode, inputs, output, args.recursive, args.format, dimensions)
    if os.path.isdir(single) or _has_magic(single):
        return _run_batch(args.mode, single, output, args.recursive, args.format, dimensions)

    if args.mode == "unpack" and is_archive(single):
        try:
            unpack_archive(single, output, args.format, only=args.only, flat=args.flat)
        except (ValueError, ConverterError) as exc:
            print(f"[ERR] {exc}", file=sys.stderr)
            return 1
        return 0
    if args.only or args.flat:
        parser.error("--only and --flat are only valid when unpacking an archive")

    out_path = output
    if os.path.isdir(out_path) or out_path.endswith(("/", "\\")):
        stem = os.path.splitext(os.path.basename(single))[0]
        ext = ".cadz" if args.mode == "pack" else f".{args.format}"
        out_path = os.path.join(out_path, stem + ext)

    try:
        if args.mode == "pack":
            pack_cad(single, out_path, dimensions=dimensions)
        else:
            unpack_cad(single, out_path)
    except ConverterError as exc:
        print(f"[ERR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
