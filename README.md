# CADZ — 2D CAD Geometry Extractor & Compressor

A lightweight, MIT-licensed Python tool that extracts 2D geometry from **DWG/DXF** files, deduplicates identical and mirrored polylines, encodes coordinates with micron-level quantization + delta + ZigZag Varint, and compresses the payload with **LZMA** + **CRC32** integrity verification.

## Features

- **Supported Entities:** `LWPOLYLINE`, `POLYLINE` (with bulge arcs), `LINE`, `CIRCLE`, `ARC`, `TEXT`, `MTEXT`, `DIMENSION`, and recursive `INSERT` block expansion.
- **Properties:** layer, colour (ACI and true colour), linetype, lineweight and linetype scale per entity; `ByBlock` and layer `0` are resolved through the block reference. Layers keep colour, linetype, lineweight, on/off, frozen/locked and plot state; used linetype patterns and text styles (font, width factor) are stored.
- **Text:** alignment, alignment point, width factor and oblique angle for `TEXT`; attachment point and column width for `MTEXT`.
- **Dimensions:** stored as real `DIMENSION` entities (definition points, style, per-dimension overrides) together with their original graphics, so the displayed value, text position and arrows are restored exactly as the CAD system drew them.
- **Mirror-Aware Deduplication:** Automatically detects identical, X-mirrored, Y-mirrored, and XY-mirrored polylines and stores each unique shape only once.
- **Batch Processing:** Pack or unpack entire folders, glob patterns or explicit file lists (with `-r`/`--recursive` support and per-file + total size summary).
- **Archives:** `--archive` packs any number of drawings into a single `.cadz` file that can be listed, extracted completely or entry by entry.
- **Compact Binary Format (`.cadz`):** `0.001 mm` (1 micron) quantization, delta encoding, ZigZag LEB128 Varints, LZMA extreme preset, and CRC32 checksum.
- **DWG & DXF Support:** Works natively with `.dxf` via `ezdxf`, and supports `.dwg` automatically when AutoCAD Core Console (`accoreconsole.exe`) or ODA File Converter is installed.

## Precision & Losslessness

- **Precision-Preserving (1 Micron):** Coordinates are quantized to `0.001` drawing units (1 micron for millimetre drawings; a drawing in metres is quantized to 1 mm), angles to `0.0001°`, and polyline bulges to `1e-6`. For manufacturing, CNC, and 2D CAD workflows, geometry reconstruction is **effectively lossless** within `±0.0005 mm` while eliminating sub-micron IEEE-754 floating-point noise.
- **Scope:** Strictly bit-exact IEEE-754 float preservation is not performed, and unsupported entity types (e.g., `HATCH`, `SPLINE`, `ELLIPSE`, `LEADER`, `XDATA`) are not stored. Blocks are flattened, only model space is read, and linetypes with embedded shapes or text are replaced by a plain dash pattern. `pack` prints a `WARNING` listing how many entities of each type were left out, per file and in the batch total.
- **Mirrored geometry:** Entities with a `-Z` extrusion (created by `MIRROR` or negatively scaled blocks) are converted to world coordinates. Mirrored `TEXT` keeps its exact position but is restored readable (right-aligned) rather than as mirror writing; mirrored `MTEXT` keeps its insertion point only. Entities with a tilted (3D) extrusion, polyface/polygon meshes, block attributes (`ATTRIB`), dimensions nested inside blocks, and per-vertex polyline widths are reported as skipped.
- **Batch output names:** Sub-folders are preserved for folders and glob patterns alike. If two inputs would produce the same output (e.g. `a.dwg` and `a.dxf`), the source extension is appended (`a_dwg.cadz`, `a_dxf.cadz`) instead of overwriting.

## File Format Versions

`pack` writes format version 3. Version 2 files (geometry and layers only) can still be unpacked. An archive (`--archive`) is a version 4 container holding version 3 drawings; releases before 0.4.0 reject it with an "unsupported version" error.

## Benchmarks

Version 3, one real drawing (4,517 entities + 60 dimensions, 13 layers):

| Representation | Size | vs. DWG |
| :--- | ---: | ---: |
| Original DWG | 337,528 B | 100% |
| DWG + LZMA (`xz -9e`) | 246,952 B | 73.2% |
| DXF + LZMA (`xz -9e`) | 121,416 B | 36.0% |
| CADZ v2 (geometry + layers only) | 18,965 B | 5.6% |
| **CADZ v3 (with colours, linetypes, text alignment, dimensions)** | **23,905 B** | **7.1%** (~14x) |

The figures below were measured with format version 2, which stored geometry and layers only:

| Drawing | Original | Compressed (`.cadz`) | Reduction |
| :--- | :---: | :---: | :---: |
| 2D CAD Drawing A (DWG, 599 entities) | 52,694 B | **5,853 B** | **~88.9%** (~9x) |
| 2D CAD Drawing B (DWG, 2,382 entities) | 196,984 B | **13,557 B** | **~93.1%** (~14.5x) |
| Batch of 8 DXF files | 2,747,729 B | **4,184 B** | **~99.8%** |

Version 4 archive (166 real-world drawings, compared against unpacked ASCII DXF output):

| Workload | Extracted DXF Total | Archive (`.cadz`) | Reduction |
| :--- | ---: | ---: | ---: |
| **166 real-world drawings (archive)** | 858.90 MiB (900,626,397 B) | **10.54 MiB (11,049,365 B)** | **~98.8%** (**81.5x**) |

## Installation

```bash
pip install ezdxf
```

## Usage

### Single File
```bash
# Compress DWG or DXF to .cadz
python cad_compress.py pack input.dwg output.cadz

# Decompress .cadz back to DXF or DWG
python cad_compress.py unpack output.cadz restored.dxf
```

### Without Dimensions
```bash
# Leave DIMENSION entities out for a smaller file (they are listed in the summary)
python cad_compress.py pack input.dwg output.cadz --no-dimensions
```

### Archive: Many Drawings in One File
```bash
# Any mix of files, folders and glob patterns -> ONE archive
python cad_compress.py pack a.dwg b.dxf ./more_drawings all.cadz --archive

# Inputs from a text file (one path per line, # for comments)
python cad_compress.py pack --files-from list.txt all.cadz --archive

# Show the contents
python cad_compress.py list all.cadz

# Extract everything, or only matching entries, as DXF or DWG
python cad_compress.py unpack all.cadz ./restored
python cad_compress.py unpack all.cadz ./restored --only "b.dxf" --only "sub/*" --format dwg

# Extract everything into ONE folder, without sub-folders
python cad_compress.py unpack all.cadz ./restored --flat
```

Entries keep their folder structure relative to the common parent of the inputs. `--flat` ignores those folders on extraction; entries with the same file name then get their folder as a prefix (`d1/part.dxf` -> `d1_part.dxf`). If any input cannot be read, no archive is written. All drawings share one compression stream; how much smaller that is than separate files depends on how much the drawings have in common (two unrelated real drawings: about 1%).

The same is available from Python:

```python
from cad_compress import pack_archive, list_archive, unpack_archive

pack_archive(["a.dwg", "b.dxf"], "all.cadz")
for name, original_size, stored_size in list_archive("all.cadz"):
    print(name, original_size)
unpack_archive("all.cadz", "restored", out_fmt="dxf", only=["b.dxf"])
```

### Batch Mode (Folder, Glob or Several Inputs)
```bash
# Compress all DWG/DXF files in a folder (recursively)
python cad_compress.py pack ./drawings ./out_cadz -r

# Compress matching files via glob
python cad_compress.py pack "./drawings/*.dxf" ./out_cadz

# Several inputs: one .cadz per drawing in the output folder
python cad_compress.py pack a.dwg b.dxf ./out_cadz

# Decompress all .cadz files in a folder back to DXF (or --format dwg)
python cad_compress.py unpack ./out_cadz ./restored_dxf -r --format dxf
```

## Converter limits

DWG files are read and written through an external converter (AutoCAD Core Console). A damaged drawing can make it allocate memory without end and freeze the machine, so the converter is watched and stopped when it exceeds a limit; the drawing is reported as failed and a batch continues with the next file.

| Limit | Default | Option | Environment variable |
| :--- | :--- | :--- | :--- |
| Memory | 6144 MB | `--max-memory MB` | `CADZ_MAX_MEMORY_MB` |
| Time per drawing | 600 s | `--timeout SECONDS` | `CADZ_TIMEOUT` |

`0` disables a limit. A drawing that hits the memory limit usually needs `AUDIT` and `PURGE` in the CAD program before it can be packed. The limits apply to the AutoCAD converter only, not to the ODA File Converter.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The suite builds every drawing it needs with `ezdxf`, so it runs without AutoCAD or any sample files. It covers geometry precision, mirrored (`-Z` extrusion) entities and blocks, properties and layers, text alignment, dimensions, the skip report, archives (including hostile entry names), the command line, and reading version 2 files. The DWG conversion path needs an installed converter and is not part of the default run.

To check real drawings as well, point `CADZ_SAMPLES` at a folder of `.dwg`/`.dxf` files (skipped otherwise; DWG needs AutoCAD Core Console or the ODA File Converter):

```bash
CADZ_SAMPLES=./test pytest tests/test_samples.py              # bash
$env:CADZ_SAMPLES = ".\test"; pytest tests/test_samples.py     # PowerShell
```

`tests/` holds the test suite; `test/` is just a conventional place for your own sample drawings, which are git-ignored.

## License

MIT License — see [LICENSE](LICENSE).
