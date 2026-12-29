"""Command-line interface for qrtable (encode -> HTML player, decode phone video -> tables)."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from .archive import collect_input_files, pack_tables
from .decoder import decode_videos
from .fec import plan_generations
from .qr_render import (
    DEFAULT_GRID,
    PROFILES,
    build_qr_stream,
    format_bytes,
    parse_grid,
    resolve_stream_params,
    write_html_player,
)


def _cmd_encode(args: argparse.Namespace) -> int:
    cols, rows = parse_grid(args.grid)
    files = collect_input_files([Path(p) for p in args.inputs])
    archive_bytes, report = pack_tables(files)
    bundle = build_qr_stream(
        archive_bytes,
        profile=args.profile,
        block_size=args.block_size,
        ecc=args.ecc,
        fps=args.fps,
        redundancy=args.redundancy,
    )
    out_path = write_html_player(bundle, report, Path(args.output), grid=(cols, rows))

    print("=== qrtable Encode & HTML QR Stream Complete ===")
    print(f"Tables    : {len(report.tables)}")
    for t in report.tables:
        print(
            f"  - {t.rel_path:<32} {format_bytes(t.orig_bytes):>10} "
            f"-> codec={t.codec:<12} inner={format_bytes(t.inner_bytes):>10} sha256={t.data_sha256[:12]}"
        )
    print(
        f"Archive   : {format_bytes(report.total_orig_bytes)} -> {format_bytes(report.archive_bytes)} "
        f"(ratio {report.compression_ratio:.2f}x, outer {report.outer_codec})"
    )
    per_step = min(cols * rows, bundle.total_frames)
    sys_steps = math.ceil(bundle.systematic_frames / per_step)
    full_steps = math.ceil(bundle.total_frames / per_step)
    sys_sec = sys_steps / bundle.fps
    full_sec = full_steps / bundle.fps
    print(
        f"QR Params : QR v{bundle.qr_version} ({bundle.matrix_size}x{bundle.matrix_size}), "
        f"ECC-{bundle.ecc}, block={bundle.block_size} B, gens={len(bundle.gen_ks)}, "
        f"grid={cols}x{rows} ({per_step} QRs/screen)"
    )
    print(
        f"Stream    : {bundle.total_frames} symbols ({bundle.systematic_frames} systematic + "
        f"{bundle.parity_frames} GF(256) parity) -> {full_steps} screens @ {bundle.fps} FPS"
    )
    print(
        f"Playback  : min ideal {sys_sec:.1f}s | 1 full loop {full_sec:.1f}s | "
        f"recommended recording >= {max(2, math.ceil(sys_sec * 1.4))}s"
    )
    print(f"Output    : {out_path.resolve()} ({format_bytes(out_path.stat().st_size)})")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    cols, rows = parse_grid(args.grid)
    files = collect_input_files([Path(p) for p in args.inputs])
    archive_bytes, report = pack_tables(files)
    block_size, eff_ecc, fps, red = resolve_stream_params(
        profile=args.profile,
        block_size=args.block_size,
        ecc=args.ecc,
        fps=args.fps,
        redundancy=args.redundancy,
    )
    gen_ks = plan_generations(len(archive_bytes), block_size)
    sys_frames = sum(gen_ks)
    total_frames = sum(min(256, max(k, math.ceil(k * red))) for k in gen_ks)
    per_step = min(cols * rows, total_frames)
    full_steps = math.ceil(total_frames / per_step)

    print("=== qrtable Compression Estimate ===")
    for t in report.tables:
        print(f"  - {t.rel_path:<32} {format_bytes(t.orig_bytes):>10} -> codec={t.codec}")
    print(
        f"Archive   : {format_bytes(report.total_orig_bytes)} -> {format_bytes(report.archive_bytes)} "
        f"({report.compression_ratio:.2f}x, {report.outer_codec})"
    )
    print(
        f"Estimate  : profile={args.profile} (ECC-{eff_ecc}) | grid={cols}x{rows} ({per_step} QRs/screen) | "
        f"gens={len(gen_ks)} | systematic={sys_frames} symbols | 1 loop={full_steps} screens @ {fps} FPS ~ {full_steps / fps:.1f}s"
    )
    return 0


def _cmd_decode(args: argparse.Namespace) -> int:
    videos = [Path(p) for p in args.videos]
    out_dir = Path(args.output)
    report = decode_videos(videos, out_dir, thorough=args.thorough, verbose=args.verbose)

    print("=== qrtable Video Decode Report ===")
    multi_note = f" | max {report.max_qrs_per_frame} QRs/frame" if report.max_qrs_per_frame > 1 else ""
    print(
        f"Scan      : read {report.frames_read} frames | skipped {report.frames_skipped_dup} dup | "
        f"decoded {report.qr_decoded_frames} QR frames{multi_note} | {report.elapsed_sec:.2f}s"
    )
    if not report.complete:
        if report.last_error and report.collected_symbols == 0:
            print(f"Status    : unpack/verification failed ({report.last_error})", file=sys.stderr)
            return 1
        print(
            f"Status    : incomplete ({report.collected_symbols}/{report.required_symbols} unique symbols collected)",
            file=sys.stderr,
        )
        if report.last_error:
            print(f"Rejected  : {report.last_error}", file=sys.stderr)
        for g, got, k in report.generation_status:
            need = "?" if k is None else str(k)
            print(f"  - gen {g + 1}: {got}/{need}", file=sys.stderr)
        print(
            "Hint      : pass multiple clips to combine captures (qrtable decode clip1.mov clip2.mov -o out/), "
            "or retry with --thorough to disable duplicate-frame skipping.",
            file=sys.stderr,
        )
        return 1

    print(
        f"Status    : 100% verified and restored (session {report.session_id:08x}, "
        f"{report.valid_packets_accepted} unique symbols, {report.duplicate_packets} duplicates)"
    )
    print(f"Output    : {out_dir.resolve()}")
    for f in report.extracted_files:
        print(
            f"  - {f['path']:<32} {format_bytes(f['restoredBytes']):>10} "
            f"(codec={f['codec']}, data_sha256={f['dataSha256'][:12]} OK)"
        )
    return 0


def _add_stream_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("inputs", nargs="+", help="Input table files (csv/tsv/parquet/xlsx/etc.) or directories")
    p.add_argument("--profile", choices=list(PROFILES), default="robust", help="Capture resilience profile")
    p.add_argument(
        "--grid",
        default=f"{DEFAULT_GRID[0]}x{DEFAULT_GRID[1]}",
        help="Multi-QR grid layout per screen (up to 8x8, e.g. 1x1, 2x2, 3x2, 4x3, 5x3, 6x4; default 5x3)",
    )
    p.add_argument("--block-size", type=int, default=None, help="Override payload block size in bytes")
    p.add_argument("--ecc", choices=["L", "M", "Q", "H"], default=None, help="Override QR error correction level")
    p.add_argument("--fps", type=int, default=None, help="Override default playback FPS")
    p.add_argument("--redundancy", type=float, default=None, help="GF(256) FEC redundancy multiplier (e.g. 2.0)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qrtable",
        description="Lossless multi-table compression -> offline HTML QR stream -> resilient phone-video decoder.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_enc = sub.add_parser("encode", help="Compress tables and generate an offline HTML QR stream player")
    _add_stream_args(p_enc)
    p_enc.add_argument("-o", "--output", default="qrtable_player.html", help="Output HTML player path")
    p_enc.set_defaults(func=_cmd_encode)

    p_ins = sub.add_parser("inspect", help="Estimate compressed size and playback duration without writing files")
    _add_stream_args(p_ins)
    p_ins.set_defaults(func=_cmd_inspect)

    p_dec = sub.add_parser("decode", help="Decode and verify restored tables from one or more phone-captured videos")
    p_dec.add_argument("videos", nargs="+", help="Recorded video files (.mp4/.mov/.mkv/etc.)")
    p_dec.add_argument("-o", "--output", default="restored_tables", help="Output directory for restored tables")
    p_dec.add_argument("--thorough", action="store_true", help="Scan every frame without duplicate-frame skipping")
    p_dec.add_argument("-v", "--verbose", action="store_true", help="Print per-frame decode progress")
    p_dec.set_defaults(func=_cmd_decode)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
