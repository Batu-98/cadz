"""
CADZ - Domain-specific lossless/high-precision 2D CAD geometry compressor.

Extracts 2D geometry from DWG/DXF files, deduplicates identical and mirrored
polylines, applies micron-level integer quantization + delta + ZigZag Varint
encoding, and compresses with LZMA + CRC32 integrity verification.

MIT License - Copyright (c) 2026 Batuhan Ozmen
"""

import argparse
import glob
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
import ezdxf

MAGIC = b"CADZ"
VERSION = 2
SCALE = 1000.0          # 0.001 mm (1 micron) precision
BULGE_SCALE = 1_000_000.0
ANGLE_SCALE = 10_000.0  # 0.0001 degree precision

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
    return None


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
        subprocess.run(
            [console, "/i", tmp_dwg, "/s", scr_path, "/l", "en-US"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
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
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_dxf = os.path.join(tmp_dir, "in.dxf")
        tmp_dwg = os.path.join(tmp_dir, "out.dwg")
        scr_path = os.path.join(tmp_dir, "to_dwg.scr")
        shutil.copy2(dxf_path, tmp_dxf)
        with open(scr_path, "w", encoding="ascii") as f:
            f.write(f'_ZOOM\n_E\n_SAVEAS\n2018\n"{tmp_dwg}"\n_QUIT\n_Y\n')
        subprocess.run(
            [console, "/i", tmp_dxf, "/s", scr_path, "/l", "en-US"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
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


def _iter_entities(entity, depth: int = 0):
    """Yield flat entities, recursively expanding INSERT blocks."""
    if depth > 16:
        return
    if entity.dxftype() == "INSERT":
        for child in entity.virtual_entities():
            yield from _iter_entities(child, depth + 1)
    else:
        yield entity


def pack_cad(input_path: str, output_path: str, quiet: bool = False) -> tuple[int, int]:
    """Extract geometry from DWG/DXF and write compressed .cadz file."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_dir:
        if input_path.lower().endswith(".dwg"):
            dxf_path = dwg_to_temp_dxf(input_path, tmp_dir)
        else:
            dxf_path = input_path

        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()

        layers = []
        layer_map = {}
        for l in doc.layers:
            idx = len(layers)
            layer_map[l.dxf.name] = idx
            layers.append((l.dxf.name, int(l.dxf.color), l.dxf.linetype))

        def get_layer_idx(name: str) -> int:
            if name not in layer_map:
                layer_map[name] = len(layers)
                layers.append((name, 7, "Continuous"))
            return layer_map[name]

        shapes = []
        shape_map = {}
        poly_instances = []
        lines = []
        circles = []
        arcs = []
        texts = []

        for top_ent in msp:
            for e in _iter_entities(top_ent):
                etype = e.dxftype()
                l_idx = get_layer_idx(e.dxf.layer)

                if etype in ("LWPOLYLINE", "POLYLINE"):
                    if etype == "LWPOLYLINE":
                        raw_pts = [
                            (float(p[0]), float(p[1]), float(p[2]))
                            for p in e.get_points("xyb")
                        ]
                        closed = bool(e.closed)
                    else:
                        raw_pts = [
                            (v.dxf.location.x, v.dxf.location.y, v.dxf.bulge)
                            for v in e.vertices
                        ]
                        closed = bool(e.is_closed)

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

                    poly_instances.append((l_idx, matched_idx, matched_flag, ox, oy))

                elif etype == "LINE":
                    x1 = round(e.dxf.start.x * SCALE)
                    y1 = round(e.dxf.start.y * SCALE)
                    x2 = round(e.dxf.end.x * SCALE)
                    y2 = round(e.dxf.end.y * SCALE)
                    lines.append((l_idx, x1, y1, x2, y2))

                elif etype == "CIRCLE":
                    cx = round(e.dxf.center.x * SCALE)
                    cy = round(e.dxf.center.y * SCALE)
                    r = round(e.dxf.radius * SCALE)
                    circles.append((l_idx, cx, cy, r))

                elif etype == "ARC":
                    cx = round(e.dxf.center.x * SCALE)
                    cy = round(e.dxf.center.y * SCALE)
                    r = round(e.dxf.radius * SCALE)
                    sa = round(e.dxf.start_angle * ANGLE_SCALE)
                    ea = round(e.dxf.end_angle * ANGLE_SCALE)
                    arcs.append((l_idx, cx, cy, r, sa, ea))

                elif etype in ("TEXT", "MTEXT"):
                    x = round(e.dxf.insert.x * SCALE)
                    y = round(e.dxf.insert.y * SCALE)
                    if etype == "TEXT":
                        h_txt = round(e.dxf.height * SCALE)
                        rot = round(getattr(e.dxf, "rotation", 0.0) * ANGLE_SCALE)
                        txt = e.dxf.text
                        is_mtext = 0
                    else:
                        h_txt = round(e.dxf.char_height * SCALE)
                        rot = round(getattr(e.dxf, "rotation", 0.0) * ANGLE_SCALE)
                        txt = e.text
                        is_mtext = 1
                    texts.append((l_idx, is_mtext, x, y, h_txt, rot, txt))

        payload = bytearray()

        # 1. Layers
        payload += encode_varint(len(layers))
        for name, color, ltype in layers:
            nb = name.encode("utf-8")
            lb = ltype.encode("utf-8")
            payload += encode_varint(len(nb)) + nb
            payload += encode_varint(color)
            payload += encode_varint(len(lb)) + lb

        # 2. Shapes (delta-encoded vertices)
        payload += encode_varint(len(shapes))
        for closed, norm_pts in shapes:
            payload.append(1 if closed else 0)
            payload += encode_varint(len(norm_pts))
            px, py = 0, 0
            for x, y, b in norm_pts:
                payload += encode_varint(x - px)
                payload += encode_varint(y - py)
                payload += encode_varint(b)
                px, py = x, y

        # 3. Polyline instances
        payload += encode_varint(len(poly_instances))
        for l_idx, s_idx, mflag, ox, oy in poly_instances:
            payload += encode_varint(l_idx)
            payload += encode_varint(s_idx)
            payload.append(mflag)
            payload += encode_varint(ox)
            payload += encode_varint(oy)

        # 4. Lines
        payload += encode_varint(len(lines))
        for l_idx, x1, y1, x2, y2 in lines:
            payload += encode_varint(l_idx)
            payload += encode_varint(x1)
            payload += encode_varint(y1)
            payload += encode_varint(x2 - x1)
            payload += encode_varint(y2 - y1)

        # 5. Circles
        payload += encode_varint(len(circles))
        for l_idx, cx, cy, r in circles:
            payload += encode_varint(l_idx)
            payload += encode_varint(cx)
            payload += encode_varint(cy)
            payload += encode_varint(r)

        # 6. Arcs
        payload += encode_varint(len(arcs))
        for l_idx, cx, cy, r, sa, ea in arcs:
            payload += encode_varint(l_idx)
            payload += encode_varint(cx)
            payload += encode_varint(cy)
            payload += encode_varint(r)
            payload += encode_varint(sa)
            payload += encode_varint(ea)

        # 7. Texts
        payload += encode_varint(len(texts))
        for l_idx, is_mtext, x, y, h_txt, rot, txt in texts:
            tb = txt.encode("utf-8")
            payload.append(is_mtext)
            payload += encode_varint(l_idx)
            payload += encode_varint(x)
            payload += encode_varint(y)
            payload += encode_varint(h_txt)
            payload += encode_varint(rot)
            payload += encode_varint(len(tb)) + tb

        compressed = lzma.compress(bytes(payload), preset=9 | lzma.PRESET_EXTREME)
        crc = zlib.crc32(compressed) & 0xFFFFFFFF
        header = MAGIC + struct.pack("<BI", VERSION, crc)
        with open(output_path, "wb") as f:
            f.write(header + compressed)

        in_size = os.path.getsize(input_path)
        out_size = len(header) + len(compressed)
        if not quiet:
            print(
                f"Packed {input_path} -> {output_path}\n"
                f"  Unique shapes: {len(shapes)} (from {len(poly_instances)} polylines), "
                f"Lines: {len(lines)}, Circles: {len(circles)}, Arcs: {len(arcs)}, Texts: {len(texts)}\n"
                f"  Input: {in_size} bytes -> CADZ: {out_size} bytes"
            )
        return in_size, out_size


def unpack_cad(input_path: str, output_path: str, quiet: bool = False) -> int:
    """Decompress .cadz file back into DXF or DWG."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(input_path, "rb") as f:
        data = f.read()
    if len(data) < 9 or data[:4] != MAGIC:
        raise ValueError("Invalid CADZ file header")
    version, expected_crc = struct.unpack("<BI", data[4:9])
    if version != VERSION:
        raise ValueError(f"Unsupported CADZ version: {version}")
    compressed = data[9:]
    if (zlib.crc32(compressed) & 0xFFFFFFFF) != expected_crc:
        raise ValueError("CADZ CRC32 checksum mismatch (corrupted file)")

    payload = lzma.decompress(compressed)
    pos = 0

    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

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
        is_mtext = bool(payload[pos])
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
            msp.add_text(
                txt,
                height=h_txt / SCALE,
                dxfattribs={
                    "layer": layer_names[l_idx],
                    "insert": (x / SCALE, y / SCALE),
                    "rotation": rot / ANGLE_SCALE,
                },
            )

    if output_path.lower().endswith(".dwg"):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_dxf = os.path.join(tmp_dir, "out.dxf")
            doc.saveas(tmp_dxf)
            dxf_to_dwg(tmp_dxf, output_path)
    else:
        doc.saveas(output_path)

    if not quiet:
        print(f"Unpacked {input_path} -> {output_path} ({len(msp)} entities)")
    return len(msp)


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
    elif any(ch in source for ch in ("*", "?", "[")):
        for full in sorted(glob.glob(source, recursive=recursive)):
            if os.path.isfile(full) and full.lower().endswith(exts):
                results.append((full, os.path.basename(full)))
    return results


def _run_batch(mode: str, source: str, output_dir: str, recursive: bool, out_fmt: str) -> int:
    """Run batch pack or unpack over a directory or glob pattern."""
    exts = (".dwg", ".dxf") if mode == "pack" else (".cadz",)
    items = _collect_inputs(source, exts, recursive)
    if not items:
        print(f"No matching files found for: {source}")
        return 1

    ok = 0
    errors = []
    total_in = 0
    total_out = 0

    for full_in, rel in items:
        stem, _ = os.path.splitext(rel)
        out_ext = ".cadz" if mode == "pack" else f".{out_fmt}"
        full_out = os.path.join(output_dir, stem + out_ext)
        try:
            if mode == "pack":
                in_sz, out_sz = pack_cad(full_in, full_out, quiet=True)
                total_in += in_sz
                total_out += out_sz
                pct = (1.0 - out_sz / in_sz) * 100.0 if in_sz else 0.0
                print(f"[OK] {rel} -> {stem + out_ext} ({in_sz} B -> {out_sz} B, -{pct:.1f}%)")
            else:
                cnt = unpack_cad(full_in, full_out, quiet=True)
                print(f"[OK] {rel} -> {stem + out_ext} ({cnt} entities)")
            ok += 1
        except Exception as exc:
            errors.append((rel, str(exc)))
            print(f"[ERR] {rel}: {exc}", file=sys.stderr)

    print(f"\nBatch {mode} complete: {ok}/{len(items)} succeeded.")
    if mode == "pack" and total_in > 0:
        pct = (1.0 - total_out / total_in) * 100.0
        print(f"Total size: {total_in:,} B -> {total_out:,} B (-{pct:.1f}%)")
    if errors:
        print(f"Failed ({len(errors)}):", file=sys.stderr)
        for rel, msg in errors:
            print(f"  - {rel}: {msg}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CADZ - 2D CAD (DWG/DXF) geometry extractor and compressor"
    )
    parser.add_argument("mode", choices=["pack", "unpack"], help="Operation mode")
    parser.add_argument("input", help="Input file, directory, or glob pattern")
    parser.add_argument("output", help="Output file or directory")
    parser.add_argument(
        "-r", "--recursive", action="store_true", help="Scan subdirectories recursively"
    )
    parser.add_argument(
        "--format",
        choices=["dxf", "dwg"],
        default="dxf",
        help="Target format for batch unpack (default: dxf)",
    )
    args = parser.parse_args()

    is_batch = os.path.isdir(args.input) or any(ch in args.input for ch in ("*", "?", "["))
    if is_batch:
        return _run_batch(args.mode, args.input, args.output, args.recursive, args.format)

    out_path = args.output
    if os.path.isdir(out_path) or out_path.endswith(("/", "\\")):
        stem = os.path.splitext(os.path.basename(args.input))[0]
        ext = ".cadz" if args.mode == "pack" else f".{args.format}"
        out_path = os.path.join(out_path, stem + ext)

    if args.mode == "pack":
        pack_cad(args.input, out_path)
    else:
        unpack_cad(args.input, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
