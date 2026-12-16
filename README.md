# CADZ — 2D CAD Geometry Extractor & Compressor

A lightweight, MIT-licensed Python tool that extracts 2D geometry from **DWG/DXF** files, deduplicates identical and mirrored polylines, encodes coordinates with micron-level quantization + delta + ZigZag Varint, and compresses the payload with **LZMA** + **CRC32** integrity verification.

## Features

- **Supported Entities:** `LWPOLYLINE`, `POLYLINE` (with bulge arcs), `LINE`, `CIRCLE`, `ARC`, `TEXT`, `MTEXT`, and recursive `INSERT` block expansion.
- **Mirror-Aware Deduplication:** Automatically detects identical, X-mirrored, Y-mirrored, and XY-mirrored polylines and stores each unique shape only once.
- **Compact Binary Format (`.cadz`):** `0.001 mm` (1 micron) quantization, delta encoding, ZigZag LEB128 Varints, LZMA extreme preset, and CRC32 checksum.
- **DWG & DXF Support:** Works natively with `.dxf` via `ezdxf`, and supports `.dwg` automatically when AutoCAD Core Console (`accoreconsole.exe`) or ODA File Converter is installed.

## Precision & Losslessness

- **Precision-Preserving (1 Micron):** Coordinates are quantized to `0.001 mm` (1 micron), angles to `0.0001°`, and polyline bulges to `1e-6`. For manufacturing, CNC, and 2D CAD workflows, geometry reconstruction is **effectively lossless** within `±0.0005 mm` while eliminating sub-micron IEEE-754 floating-point noise.
- **Scope:** Strictly bit-exact IEEE-754 float preservation is not performed, and unsupported entity types (e.g., `HATCH`, `DIMENSION`, `SPLINE`, `XDATA`) are not stored.

## Benchmarks

| Drawing | Original DWG | DWG (ZIP) | `.cadz` | Reduction |
| :--- | :---: | :---: | :---: | :---: |
| 2D CAD Drawing A (599 entities) | 52,694 B | 41,904 B | **5,853 B** | **~88.9%** (~9x) |
| 2D CAD Drawing B (2,382 entities) | 196,984 B | — | **13,557 B** | **~93.1%** (~14.5x) |

## Installation

```bash
pip install ezdxf
```

## Usage

```bash
# Compress DWG or DXF to .cadz
python cad_compress.py pack input.dwg output.cadz

# Decompress .cadz back to DXF or DWG
python cad_compress.py unpack output.cadz restored.dxf
```

## License

MIT License — see [LICENSE](LICENSE).
