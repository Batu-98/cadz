# CADZ — 2D CAD Geometry Extractor & Compressor

A lightweight, MIT-licensed Python tool that extracts 2D geometry from **DWG/DXF** files, deduplicates identical and mirrored polylines, encodes coordinates with micron-level quantization + delta + ZigZag Varint, and compresses the payload with **LZMA** + **CRC32** integrity verification.

## Features

- **Supported Entities:** `LWPOLYLINE`, `POLYLINE` (with bulge arcs), `LINE`, `CIRCLE`, `ARC`, `TEXT`, `MTEXT`, and recursive `INSERT` block expansion.
- **Mirror-Aware Deduplication:** Automatically detects identical, X-mirrored, Y-mirrored, and XY-mirrored polylines and stores each unique shape only once.
- **Compact Binary Format (`.cadz`):** `0.001 mm` (1 micron) quantization, delta encoding, ZigZag LEB128 Varints, LZMA extreme preset, and CRC32 checksum.
- **DWG & DXF Support:** Works natively with `.dxf` via `ezdxf`, and supports `.dwg` automatically when AutoCAD Core Console (`accoreconsole.exe`) or ODA File Converter is installed.

## Benchmarks

| File | Original DWG | DWG (ZIP) | `.cadz` | Reduction |
| :--- | :---: | :---: | :---: | :---: |
| Rollform 13-station layout (599 entities) | 52,694 B | 41,904 B | **5,853 B** | **~88.9%** (~9x) |
| Sample layout with blocks & arcs (2,382 entities) | 196,984 B | — | **13,557 B** | **~93.1%** (~14.5x) |

## Installation

`ash
pip install ezdxf
`

## Usage

`ash
# Compress DWG or DXF to .cadz
python cad_compress.py pack input.dwg output.cadz

# Decompress .cadz back to DXF or DWG
python cad_compress.py unpack output.cadz restored.dxf
`

## License

MIT License — see [LICENSE](LICENSE).
