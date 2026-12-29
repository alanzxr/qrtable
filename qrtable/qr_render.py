"""QR matrix encoder and zero-dependency offline HTML animated QR stream player."""

from __future__ import annotations

import base64
import html
import json
import math
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import segno

from .archive import ArchiveReport
from .fec import MAX_GEN_K, encode_stream
from .protocol import PACKET_OVERHEAD, Packet, derive_session_id, pack_packet

# Max payload block_size fitting into ISO 18004 QR v40 byte mode per ECC level.
MAX_BLOCK_SIZE_BY_ECC: dict[str, int] = {
    "L": 2953 - PACKET_OVERHEAD,
    "M": 2331 - PACKET_OVERHEAD,
    "Q": 1663 - PACKET_OVERHEAD,
    "H": 1273 - PACKET_OVERHEAD,
}

DEFAULT_GRID: tuple[int, int] = (5, 3)
GRID_PRESETS: tuple[tuple[int, int], ...] = (
    (1, 1),
    (2, 1),
    (2, 2),
    (3, 2),
    (4, 3),
    (5, 3),
    (6, 4),
)
_MAX_GRID_SIDE = 8

PROFILES: dict[str, dict[str, Any]] = {
    "ultra": {
        "label": "Ultra resilient (small screen / low light / heavy shake)",
        "block_size": 220,
        "ecc": "Q",
        "fps": 5,
        "redundancy": 2.2,
    },
    "robust": {
        "label": "Robust handheld (default, glare & Moire resistant)",
        "block_size": 380,
        "ecc": "M",
        "fps": 6,
        "redundancy": 2.0,
    },
    "balanced": {
        "label": "Balanced speed (steady desktop close-up)",
        "block_size": 520,
        "ecc": "L",
        "fps": 8,
        "redundancy": 1.8,
    },
    "fast": {
        "label": "Fast tripod (HD/4K display + fixed mount)",
        "block_size": 780,
        "ecc": "L",
        "fps": 10,
        "redundancy": 1.6,
    },
}


@dataclass(frozen=True)
class QrStreamBundle:
    session_id: int
    qr_version: int
    matrix_size: int
    ecc: str
    block_size: int
    gen_ks: list[int]
    total_frames: int
    systematic_frames: int
    parity_frames: int
    fps: int
    redundancy: float
    packed_bitgrids: bytes  # total_frames * ceil(matrix_size^2 / 8)
    frame_meta: list[tuple[int, int, int]]  # (gen_idx, symbol_id, is_parity)


def parse_grid(grid: str | tuple[int, int]) -> tuple[int, int]:
    """Parse and validate a multi-QR layout grid such as '2x2', '3x2', '1x1', or (2, 2)."""
    if isinstance(grid, tuple):
        if len(grid) != 2:
            raise ValueError(f"Grid tuple must have 2 elements (cols, rows), got {grid!r}.")
        cols, rows = int(grid[0]), int(grid[1])
    else:
        raw = str(grid).strip().lower().replace("×", "x")
        parts = raw.split("x")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise ValueError(f'Invalid grid "{grid}". Expected format like 1x1, 2x2, 3x2, 5x3, or 6x4.')
        cols, rows = int(parts[0]), int(parts[1])
    if not (1 <= cols <= _MAX_GRID_SIDE and 1 <= rows <= _MAX_GRID_SIDE):
        raise ValueError(f"Grid dimensions must be between 1 and {_MAX_GRID_SIDE}, got {cols}x{rows}.")
    return cols, rows


def _qr_matrix_to_packed_bits(matrix: Any) -> tuple[int, bytes]:
    """Pack segno QR matrix (dim x dim) into MSB-first tightly packed bytes."""
    arr = np.asarray(matrix, dtype=np.uint8)
    return arr.shape[0], np.packbits(arr.ravel(), bitorder="big").tobytes()


def resolve_stream_params(
    *,
    profile: str = "robust",
    block_size: int | None = None,
    ecc: str | None = None,
    fps: int | None = None,
    redundancy: float | None = None,
) -> tuple[int, str, int, float]:
    """Resolve and validate QR stream parameters from a profile and optional CLI overrides."""
    if profile not in PROFILES:
        raise ValueError(f'Unknown profile "{profile}". Valid: {", ".join(PROFILES)}.')
    cfg = PROFILES[profile]
    eff_block_size = int(block_size if block_size is not None else cfg["block_size"])
    eff_ecc = str(ecc if ecc is not None else cfg["ecc"]).upper()
    if eff_ecc not in MAX_BLOCK_SIZE_BY_ECC:
        raise ValueError(f'Unknown QR ECC level "{eff_ecc}". Valid: L, M, Q, H.')
    max_bs = MAX_BLOCK_SIZE_BY_ECC[eff_ecc]
    if not (16 <= eff_block_size <= max_bs):
        raise ValueError(
            f"block_size must be in [16, {max_bs}] for QR ECC-{eff_ecc}, got {eff_block_size}."
        )
    eff_fps = max(1, min(20, int(fps if fps is not None else cfg["fps"])))
    raw_red = float(redundancy if redundancy is not None else cfg["redundancy"])
    if not math.isfinite(raw_red):
        raise ValueError(f"redundancy must be finite, got {raw_red}.")
    eff_red = max(1.0, raw_red)
    return eff_block_size, eff_ecc, eff_fps, eff_red


def build_qr_stream(
    archive_bytes: bytes,
    *,
    profile: str = "robust",
    block_size: int | None = None,
    ecc: str | None = None,
    fps: int | None = None,
    redundancy: float | None = None,
    max_k: int = MAX_GEN_K,
) -> QrStreamBundle:
    """Encode a compressed archive into FEC packets and ISO 18004 binary QR bitgrids."""
    if not archive_bytes:
        raise ValueError("archive_bytes must not be empty.")
    eff_block_size, eff_ecc, eff_fps, eff_red = resolve_stream_params(
        profile=profile,
        block_size=block_size,
        ecc=ecc,
        fps=fps,
        redundancy=redundancy,
    )

    session_id = derive_session_id(archive_bytes)
    gen_ks, symbols = encode_stream(
        archive_bytes,
        block_size=eff_block_size,
        redundancy=eff_red,
        max_k=max_k,
    )
    num_gens = len(gen_ks)

    packed_frames: list[bytes] = []
    frame_meta: list[tuple[int, int, int]] = []
    qr_version: int | None = None
    matrix_size: int | None = None
    systematic_count = 0

    for sym in symbols:
        pkt = Packet(
            session_id=session_id,
            total_bytes=len(archive_bytes),
            num_gens=num_gens,
            gen_idx=sym.gen_idx,
            gen_k=sym.gen_k,
            symbol_id=sym.symbol_id,
            block_size=eff_block_size,
            payload=sym.payload,
        )
        raw_pkt = pack_packet(pkt)
        qr = segno.make(raw_pkt, mode="byte", error=eff_ecc, boost_error=False)
        dim, packed = _qr_matrix_to_packed_bits(qr.matrix)
        if qr_version is None:
            qr_version = int(qr.version)
            matrix_size = dim
        elif dim != matrix_size:
            raise RuntimeError(f"Non-uniform QR matrix dimension: {dim} != {matrix_size}.")
        packed_frames.append(packed)
        is_parity = 1 if sym.symbol_id >= sym.gen_k else 0
        if not is_parity:
            systematic_count += 1
        frame_meta.append((sym.gen_idx, sym.symbol_id, is_parity))

    assert qr_version is not None and matrix_size is not None
    return QrStreamBundle(
        session_id=session_id,
        qr_version=qr_version,
        matrix_size=matrix_size,
        ecc=eff_ecc,
        block_size=eff_block_size,
        gen_ks=gen_ks,
        total_frames=len(packed_frames),
        systematic_frames=systematic_count,
        parity_frames=len(packed_frames) - systematic_count,
        fps=eff_fps,
        redundancy=eff_red,
        packed_bitgrids=b"".join(packed_frames),
        frame_meta=frame_meta,
    )


def render_qr_frame_image(
    packed_bitgrids: bytes,
    frame_idx: int,
    matrix_size: int,
    *,
    module_px: int = 6,
    quiet_modules: int = 5,
    fg_level: int = 0,
    bg_level: int = 245,
) -> np.ndarray:
    """Render a single packed QR bitgrid into a grayscale uint8 image."""
    bytes_per_frame = math.ceil((matrix_size * matrix_size) / 8)
    start = frame_idx * bytes_per_frame
    chunk = np.frombuffer(packed_bitgrids[start : start + bytes_per_frame], dtype=np.uint8)
    bits = np.unpackbits(chunk, bitorder="big")[: matrix_size * matrix_size].reshape((matrix_size, matrix_size))

    full_mods = matrix_size + 2 * quiet_modules
    grid = np.full((full_mods, full_mods), bg_level, dtype=np.uint8)
    grid[quiet_modules : quiet_modules + matrix_size, quiet_modules : quiet_modules + matrix_size] = np.where(
        bits == 1, fg_level, bg_level
    )
    return np.repeat(np.repeat(grid, module_px, axis=0), module_px, axis=1)


def render_qr_grid_image(
    packed_bitgrids: bytes,
    frame_indices: list[int],
    matrix_size: int,
    cols: int,
    rows: int,
    *,
    module_px: int = 5,
    quiet_modules: int = 5,
    gap_modules: int = 3,
    fg_level: int = 0,
    bg_level: int = 235,
    canvas_level: int = 16,
) -> np.ndarray:
    """Render up to cols*rows QR bitgrids into a single multi-QR grid image."""
    tile_px = (matrix_size + 2 * quiet_modules) * module_px
    gap_px = gap_modules * module_px
    grid_w = cols * tile_px + (cols - 1) * gap_px
    grid_h = rows * tile_px + (rows - 1) * gap_px
    canvas = np.full((grid_h, grid_w), canvas_level, dtype=np.uint8)
    for slot, frame_idx in enumerate(frame_indices[: cols * rows]):
        r, c = divmod(slot, cols)
        tile = render_qr_frame_image(
            packed_bitgrids,
            frame_idx,
            matrix_size,
            module_px=module_px,
            quiet_modules=quiet_modules,
            fg_level=fg_level,
            bg_level=bg_level,
        )
        y0 = r * (tile_px + gap_px)
        x0 = c * (tile_px + gap_px)
        canvas[y0 : y0 + tile_px, x0 : x0 + tile_px] = tile
    return canvas


def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _safe_script_json(obj: Any) -> str:
    """Serialize JSON safely for inline <script> embedding (prevents </script> and <!-- breakouts)."""
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_html_player(
    bundle: QrStreamBundle,
    archive_report: ArchiveReport,
    *,
    title: str = "qrtable · Live QR Stream Player",
    grid: str | tuple[int, int] = DEFAULT_GRID,
) -> str:
    """Generate a 100% offline, self-contained HTML player rendering the QR stream smoothly on canvas."""
    default_cols, default_rows = parse_grid(grid)
    compressed_grids = zlib.compress(bundle.packed_bitgrids, level=9)
    grids_b64 = base64.b64encode(compressed_grids).decode("ascii")

    meta_json = _safe_script_json(bundle.frame_meta)
    tables_summary = [
        {
            "path": t.rel_path,
            "orig": format_bytes(t.orig_bytes),
            "codec": t.codec,
            "sha": t.data_sha256[:12],
        }
        for t in archive_report.tables
    ]

    grid_options = list(GRID_PRESETS)
    if (default_cols, default_rows) not in grid_options:
        grid_options.append((default_cols, default_rows))
    grid_options_html = "\n          ".join(
        f'<option value="{c}x{r}"{" selected" if (c, r) == (default_cols, default_rows) else ""}>'
        f"{c}×{r} ({c * r} QR{'' if c * r == 1 else 's'})</option>"
        for c, r in grid_options
    )

    cfg_json = _safe_script_json(
        {
            "sessionId": f"{bundle.session_id:08x}",
            "qrVersion": bundle.qr_version,
            "dim": bundle.matrix_size,
            "bytesPerFrame": math.ceil((bundle.matrix_size * bundle.matrix_size) / 8),
            "totalFrames": bundle.total_frames,
            "systematicFrames": bundle.systematic_frames,
            "parityFrames": bundle.parity_frames,
            "numGens": len(bundle.gen_ks),
            "ecc": bundle.ecc,
            "blockSize": bundle.block_size,
            "defaultFps": bundle.fps,
            "defaultCols": default_cols,
            "defaultRows": default_rows,
            "origBytes": format_bytes(archive_report.total_orig_bytes),
            "archiveBytes": format_bytes(archive_report.archive_bytes),
            "ratio": f"{archive_report.compression_ratio:.2f}x",
            "outerCodec": archive_report.outer_codec,
            "tables": tables_summary,
        }
    )

    safe_title = html.escape(title)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  :root {{
    color-scheme: dark;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    height: 100%;
    background: #101417;
    color: #e6eff2;
    overflow: hidden;
  }}
  .app {{
    height: 100%;
    display: grid;
    grid-template-rows: auto 1fr auto;
    gap: 10px;
    padding: 12px 18px;
  }}
  .topbar {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    flex-wrap: nowrap;
    background: #182026;
    border: 1px solid #28353e;
    border-radius: 10px;
    padding: 8px 14px;
    font-size: 13px;
  }}
  .topbar-meta {{
    min-width: 0;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }}
  #live-status {{
    flex-shrink: 0;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  .brand {{
    font-weight: 700;
    color: #7ee3d4;
    margin-right: 10px;
  }}
  .pill {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 99px;
    font-size: 12px;
    font-weight: 600;
    background: #22303a;
    color: #cde3e8;
    margin-right: 6px;
  }}
  .pill.sys {{ background: #14433b; color: #8ef0dc; }}
  .pill.par {{ background: #4a3312; color: #ffd48a; }}
  .stage {{
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 0;
    position: relative;
  }}
  canvas {{
    display: block;
    image-rendering: pixelated;
    image-rendering: crisp-edges;
    border-radius: 8px;
    box-shadow: 0 12px 42px rgba(0, 0, 0, 0.55);
  }}
  .controls {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
    background: #182026;
    border: 1px solid #28353e;
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 13px;
  }}
  .ctrl-group {{
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }}
  button {{
    border: 1px solid #35505e;
    background: #21313b;
    color: #eaf5f7;
    padding: 6px 12px;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }}
  button.primary {{
    background: #147a70;
    border-color: #1c9a8d;
    color: #fff;
  }}
  button:hover {{ filter: brightness(1.1); }}
  select {{
    border: 1px solid #35505e;
    background: #21313b;
    color: #eaf5f7;
    padding: 5px 8px;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }}
  label {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: #b7ccd3;
  }}
  input[type="range"] {{ accent-color: #1fb5a4; width: 100px; }}
  .progress-wrap {{
    flex: 1 1 200px;
    min-width: 160px;
  }}
  .progress-track {{
    height: 7px;
    background: #27343d;
    border-radius: 99px;
    overflow: hidden;
  }}
  .progress-bar {{
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, #1aa395, #5ee3cf);
  }}
  .hint {{ color: #8da6ae; font-size: 12px; margin-top: 3px; }}
  .drawer {{
    position: fixed;
    right: 18px;
    top: 62px;
    width: min(420px, 92vw);
    max-height: 72vh;
    overflow: auto;
    background: #182026;
    border: 1px solid #314450;
    border-radius: 10px;
    padding: 12px 14px;
    font-size: 12.5px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.6);
    z-index: 20;
  }}
  .drawer[hidden] {{ display: none; }}
  .drawer table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
  .drawer th, .drawer td {{ text-align: left; padding: 4px 6px; border-bottom: 1px solid #26343d; }}
  .drawer th {{ color: #8da6ae; font-weight: 600; }}
  body.zen .topbar, body.zen .controls {{ opacity: 0.14; transition: opacity 0.2s; }}
  body.zen .topbar:hover, body.zen .controls:hover {{ opacity: 1; }}
</style>
</head>
<body>
<div class="app">
  <div class="topbar">
    <div class="topbar-meta">
      <span class="brand">qrtable</span>
      <span id="meta-pills"></span>
    </div>
    <div id="live-status">Decompressing embedded QR stream...</div>
  </div>

  <div class="stage" id="stage">
    <canvas id="qr-canvas" aria-label="QR data stream"></canvas>
  </div>

  <div class="controls">
    <div class="ctrl-group">
      <button id="btn-play" class="primary" type="button">Pause (Space)</button>
      <button id="btn-restart" type="button">Restart (R)</button>
      <button id="btn-zen" type="button">Zen Fullscreen (F)</button>
      <button id="btn-info" type="button">Tables</button>
    </div>

    <div class="ctrl-group">
      <label>Grid
        <select id="sel-grid">
          {grid_options_html}
        </select>
      </label>
      <label>FPS <input id="rng-fps" type="range" min="1" max="20" step="1"><span id="val-fps"></span></label>
      <label>Scale <input id="rng-scale" type="range" min="45" max="98" step="1" value="90"><span id="val-scale">90%</span></label>
      <label>White <input id="rng-bright" type="range" min="185" max="255" step="5" value="235"><span id="val-bright">92%</span></label>
    </div>

    <div class="progress-wrap">
      <div class="progress-track"><div id="prog-bar" class="progress-bar"></div></div>
      <div id="prog-hint" class="hint"></div>
    </div>
  </div>
</div>

<div id="info-drawer" class="drawer" hidden></div>

<script>
const CFG = {cfg_json};
const FRAME_META = {meta_json};
const GRIDS_ZLIB_B64 = "{grids_b64}";

const $ = (id) => document.getElementById(id);
const canvas = $('qr-canvas');
const ctx = canvas.getContext('2d', {{ alpha: false }});

let rawGrids = null;
let playing = true;
let fps = CFG.defaultFps;
let gridCols = CFG.defaultCols;
let gridRows = CFG.defaultRows;
let scalePct = 90;
let bgWhite = 235;
let stepIdx = 0;
let loopsDone = 0;
let lastTick = 0;
let physMod = 4;
let offCanvas = document.createElement('canvas');
let offCtx = offCanvas.getContext('2d', {{ alpha: false }});
let offImgData = null;

const QUIET_MODS = 5; // 5-module quiet zone (>= 4 required by ISO 18004)
const GAP_MODS = 3;   // dark separator gap between adjacent QR tiles

function effectiveLayout() {{
  const total = CFG.totalFrames;
  const want = gridCols * gridRows;
  const perStep = Math.min(want, total);
  let cols = gridCols;
  let rows = gridRows;
  if (perStep < want) {{
    rows = Math.max(1, Math.min(gridRows, Math.round(Math.sqrt((perStep * gridRows) / gridCols))));
    cols = Math.min(gridCols, Math.ceil(perStep / rows));
    rows = Math.ceil(perStep / cols);
  }}
  const totalSteps = Math.ceil(total / perStep);
  return {{ cols, rows, perStep, totalSteps }};
}}

async function decompressZlibBase64(b64) {{
  const binStr = atob(b64);
  const bytes = new Uint8Array(binStr.length);
  for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
  const stream = new Response(bytes).body.pipeThrough(new DecompressionStream('deflate'));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}}

function setupOffscreen() {{
  const full = CFG.dim + QUIET_MODS * 2;
  offCanvas.width = full;
  offCanvas.height = full;
  offImgData = offCtx.createImageData(full, full);
}}

function resizeDisplayCanvas() {{
  const stage = $('stage');
  const {{ cols, rows }} = effectiveLayout();
  const fullMods = CFG.dim + QUIET_MODS * 2;
  const gridModsW = cols * fullMods + (cols - 1) * GAP_MODS;
  const gridModsH = rows * fullMods + (rows - 1) * GAP_MODS;
  const availW = Math.floor(stage.clientWidth * (scalePct / 100));
  const availH = Math.floor(stage.clientHeight * (scalePct / 100));
  const dpr = window.devicePixelRatio || 1;
  // Snap every module across the entire grid to exact integer physical pixels to suppress Moire.
  physMod = Math.max(2, Math.floor(Math.min((availW * dpr) / gridModsW, (availH * dpr) / gridModsH)));
  const physW = physMod * gridModsW;
  const physH = physMod * gridModsH;
  const cssW = physW / dpr;
  const cssH = physH / dpr;
  if (canvas.width !== physW || canvas.height !== physH) {{
    canvas.width = physW;
    canvas.height = physH;
  }}
  canvas.style.width = `${{cssW}}px`;
  canvas.style.height = `${{cssH}}px`;
}}

function renderTileToOffscreen(idx) {{
  const q = QUIET_MODS;
  const dim = CFG.dim;
  const full = dim + q * 2;
  const data = offImgData.data;
  const bg = bgWhite;

  for (let p = 0; p < data.length; p += 4) {{
    data[p] = bg;
    data[p + 1] = bg;
    data[p + 2] = bg;
    data[p + 3] = 255;
  }}

  const baseByte = idx * CFG.bytesPerFrame;
  let bitPos = 0;
  for (let r = 0; r < dim; r++) {{
    const outRow = (r + q) * full + q;
    for (let c = 0; c < dim; c++) {{
      const b = rawGrids[baseByte + (bitPos >> 3)];
      if ((b & (0x80 >> (bitPos & 7))) !== 0) {{
        const p = (outRow + c) * 4;
        data[p] = 0;
        data[p + 1] = 0;
        data[p + 2] = 0;
      }}
      bitPos++;
    }}
  }}
  offCtx.putImageData(offImgData, 0, 0);
}}

function drawStep(curStep) {{
  if (!rawGrids) return;
  const {{ cols, rows, perStep, totalSteps }} = effectiveLayout();
  const s = ((curStep % totalSteps) + totalSteps) % totalSteps;
  const fullMods = CFG.dim + QUIET_MODS * 2;
  const tilePhys = physMod * fullMods;
  const gapPhys = physMod * GAP_MODS;

  ctx.fillStyle = '#101417';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.imageSmoothingEnabled = false;

  const loopShift = loopsDone % perStep;
  let hasSys = false;
  let hasPar = false;
  for (let slot = 0; slot < perStep; slot++) {{
    const symOffset = (slot + loopShift) % perStep;
    const idx = (s * perStep + symOffset) % CFG.totalFrames;
    renderTileToOffscreen(idx);
    const r = Math.floor(slot / cols);
    const c = slot % cols;
    ctx.drawImage(offCanvas, c * (tilePhys + gapPhys), r * (tilePhys + gapPhys), tilePhys, tilePhys);
    if (FRAME_META[idx][2]) hasPar = true;
    else hasSys = true;
  }}

  const pct = (((s + 1) / totalSteps) * 100).toFixed(1);
  $('prog-bar').style.width = `${{pct}}%`;
  const kind = hasSys && hasPar ? 'Mixed' : (hasPar ? 'Parity' : 'Data');
  const kindCls = hasPar && !hasSys ? 'par' : 'sys';
  const statusEl = $('live-status');
  statusEl.replaceChildren();
  const badge = document.createElement('span');
  badge.className = `pill ${{kindCls}}`;
  badge.textContent = kind;
  const unit = perStep === 1 ? 'Frame' : 'Screen';
  const detail = ` ${{unit}} ${{s + 1}}/${{totalSteps}} · Loop ${{loopsDone}}`;
  statusEl.append(badge, document.createTextNode(detail));

  const sysSteps = Math.ceil(CFG.systematicFrames / perStep);
  const sysSec = (sysSteps / fps).toFixed(1);
  const fullSec = (totalSteps / fps).toFixed(1);
  $('prog-hint').textContent =
    `Record at 30/60fps for >= ${{Math.max(2, Math.ceil(Number(sysSec) * 1.4))}}s (${{perStep}} QR${{perStep === 1 ? '' : 's'}}/screen, min ${{CFG.systematicFrames}} symbols, ${{fullSec}}s/loop, start/stop anytime)`;
}}

function tick(now) {{
  requestAnimationFrame(tick);
  if (!playing || !rawGrids) return;
  const interval = 1000 / fps;
  if (now - lastTick >= interval) {{
    lastTick = now - ((now - lastTick) % interval);
    const {{ totalSteps }} = effectiveLayout();
    stepIdx++;
    if (stepIdx >= totalSteps) {{
      stepIdx = 0;
      loopsDone++;
    }}
    drawStep(stepIdx);
  }}
}}

function renderHeaderAndDrawer() {{
  const pills = $('meta-pills');
  const items = [
    `Session ${{CFG.sessionId}}`,
    `${{CFG.tables.length}} ${{CFG.tables.length === 1 ? 'table' : 'tables'}}`,
    `${{CFG.origBytes}} → ${{CFG.archiveBytes}} (${{CFG.ratio}}, ${{CFG.outerCodec}})`,
    `QR v${{CFG.qrVersion}} (${{CFG.dim}}×${{CFG.dim}}, ECC-${{CFG.ecc}})`
  ];
  for (const t of items) {{
    const s = document.createElement('span');
    s.className = 'pill';
    s.textContent = t;
    pills.append(s);
  }}

  const drawer = $('info-drawer');
  const h = document.createElement('strong');
  h.textContent = `Packed Tables (${{CFG.tables.length}} ${{CFG.tables.length === 1 ? 'file' : 'files'}}, ratio ${{CFG.ratio}})`;
  const tbl = document.createElement('table');
  const thead = document.createElement('thead');
  const hr = document.createElement('tr');
  for (const col of ['File', 'Original', 'Codec', 'Data SHA256']) {{
    const th = document.createElement('th');
    th.textContent = col;
    hr.append(th);
  }}
  thead.append(hr);
  const tbody = document.createElement('tbody');
  for (const row of CFG.tables) {{
    const tr = document.createElement('tr');
    for (const val of [row.path, row.orig, row.codec, row.sha]) {{
      const td = document.createElement('td');
      td.textContent = val;
      tr.append(td);
    }}
    tbody.append(tr);
  }}
  tbl.append(thead, tbody);
  drawer.append(h, tbl);
}}

function wireControls() {{
  $('sel-grid').addEventListener('change', (e) => {{
    const [c, r] = e.target.value.split('x').map(Number);
    gridCols = c;
    gridRows = r;
    stepIdx = 0;
    loopsDone = 0;
    lastTick = performance.now();
    resizeDisplayCanvas();
    drawStep(0);
    e.target.blur();
  }});

  $('rng-fps').value = String(fps);
  $('val-fps').textContent = `${{fps}} FPS`;
  $('rng-fps').addEventListener('input', (e) => {{
    fps = Number(e.target.value);
    $('val-fps').textContent = `${{fps}} FPS`;
    drawStep(stepIdx);
  }});

  $('rng-scale').addEventListener('input', (e) => {{
    scalePct = Number(e.target.value);
    $('val-scale').textContent = `${{scalePct}}%`;
    resizeDisplayCanvas();
    drawStep(stepIdx);
  }});

  $('rng-bright').addEventListener('input', (e) => {{
    bgWhite = Number(e.target.value);
    $('val-bright').textContent = `${{Math.round((bgWhite / 255) * 100)}}%`;
    drawStep(stepIdx);
  }});

  const togglePlay = () => {{
    playing = !playing;
    $('btn-play').textContent = playing ? 'Pause (Space)' : 'Resume (Space)';
    if (playing) lastTick = performance.now();
  }};
  const restartStream = () => {{
    stepIdx = 0;
    loopsDone = 0;
    lastTick = performance.now();
    drawStep(0);
  }};
  $('btn-play').addEventListener('click', togglePlay);
  $('btn-restart').addEventListener('click', restartStream);
  $('btn-zen').addEventListener('click', () => {{
    document.body.classList.toggle('zen');
    if (document.body.classList.contains('zen') && !document.fullscreenElement) {{
      document.documentElement.requestFullscreen?.().catch(() => {{}});
    }} else if (!document.body.classList.contains('zen') && document.fullscreenElement) {{
      document.exitFullscreen?.().catch(() => {{}});
    }}
  }});
  document.addEventListener('fullscreenchange', () => {{
    if (!document.fullscreenElement) {{
      document.body.classList.remove('zen');
    }}
  }});
  $('btn-info').addEventListener('click', () => {{
    $('info-drawer').hidden = !$('info-drawer').hidden;
  }});

  window.addEventListener('resize', () => {{
    resizeDisplayCanvas();
    drawStep(stepIdx);
  }});
  window.addEventListener('keydown', (e) => {{
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.code === 'Space') {{ e.preventDefault(); togglePlay(); }}
    else if (e.key === 'r' || e.key === 'R') {{ restartStream(); }}
    else if (e.key === 'f' || e.key === 'F') {{ $('btn-zen').click(); }}
  }});
}}

async function boot() {{
  renderHeaderAndDrawer();
  setupOffscreen();
  wireControls();
  resizeDisplayCanvas();
  rawGrids = await decompressZlibBase64(GRIDS_ZLIB_B64);
  drawStep(0);
  lastTick = performance.now();
  requestAnimationFrame(tick);
}}

boot().catch((err) => {{
  $('live-status').textContent = `Initialization failed: ${{err.message}}`;
}});
</script>
</body>
</html>
"""


def write_html_player(
    bundle: QrStreamBundle,
    archive_report: ArchiveReport,
    output_html: Path,
    *,
    title: str = "qrtable · Live QR Stream Player",
    grid: str | tuple[int, int] = DEFAULT_GRID,
) -> Path:
    html_text = build_html_player(bundle, archive_report, title=title, grid=grid)
    output_html.parent.mkdir(parents=True, exist_ok=True)
    output_html.write_text(html_text, encoding="utf-8")
    return output_html
