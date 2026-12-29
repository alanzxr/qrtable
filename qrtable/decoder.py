"""Resilient phone-captured QR video decoder with anti-Moire/glare preprocessing cascade."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import zxingcpp

from .archive import MAX_ARCHIVE_BYTES, unpack_tables
from .fec import MultiGenFecCollector
from .protocol import Packet, unpack_packet

_MAX_TRACKED_STREAMS = 64


@dataclass(frozen=True)
class DecodeReport:
    session_id: int
    complete: bool
    frames_read: int
    frames_skipped_dup: int
    qr_decoded_frames: int
    valid_packets_accepted: int
    duplicate_packets: int
    elapsed_sec: float
    collected_symbols: int
    required_symbols: int
    generation_status: list[tuple[int, int, int | None]]
    extracted_files: list[dict[str, Any]]
    last_error: str | None = None
    max_qrs_per_frame: int = 0


_NormalizedBox = tuple[float, float, float, float]
_StreamKey = tuple[int, int, int, int]  # (session_id, total_bytes, num_gens, block_size)
_PacketKey = tuple[int, int, int, int, int, int]


def _packet_key(pkt: Packet) -> _PacketKey:
    return (pkt.session_id, pkt.total_bytes, pkt.num_gens, pkt.block_size, pkt.gen_idx, pkt.symbol_id)


def _merge_roi(a: _NormalizedBox | None, b: _NormalizedBox | None) -> _NormalizedBox | None:
    if a is None:
        return b
    if b is None:
        return a
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _merge_results(
    acc: dict[_PacketKey, Packet],
    acc_roi: _NormalizedBox | None,
    pkts: list[Packet],
    roi: _NormalizedBox | None,
) -> _NormalizedBox | None:
    for pkt in pkts:
        acc.setdefault(_packet_key(pkt), pkt)
    if pkts:
        acc_roi = _merge_roi(acc_roi, roi)
    return acc_roi


def _extract_packets_and_roi(
    gray: np.ndarray,
    *,
    binarizer: zxingcpp.Binarizer = zxingcpp.Binarizer.LocalAverage,
) -> tuple[list[Packet], _NormalizedBox | None]:
    results = zxingcpp.read_barcodes(
        gray,
        formats=zxingcpp.BarcodeFormat.QRCode,
        try_rotate=True,
        try_downscale=True,
        binarizer=binarizer,
    )
    h, w = gray.shape[:2]
    packets: list[Packet] = []
    roi: _NormalizedBox | None = None
    for r in results:
        if r.bytes:
            pkt = unpack_packet(r.bytes)
            if pkt is not None:
                packets.append(pkt)
                pos = getattr(r, "position", None)
                if pos is not None and w > 0 and h > 0:
                    xs = (pos.top_left.x, pos.top_right.x, pos.bottom_right.x, pos.bottom_left.x)
                    ys = (pos.top_left.y, pos.top_right.y, pos.bottom_right.y, pos.bottom_left.y)
                    bx0 = max(0.0, min(xs) / float(w))
                    by0 = max(0.0, min(ys) / float(h))
                    bx1 = min(1.0, max(xs) / float(w))
                    by1 = min(1.0, max(ys) / float(h))
                    if bx1 > bx0 and by1 > by0:
                        if roi is None:
                            roi = (bx0, by0, bx1, by1)
                        else:
                            roi = (
                                min(roi[0], bx0),
                                min(roi[1], by0),
                                max(roi[2], bx1),
                                max(roi[3], by1),
                            )
    return packets, roi


def _run_recovery_stages(
    work: np.ndarray,
    acc: dict[_PacketKey, Packet],
    acc_roi: _NormalizedBox | None,
    target_qrs: int,
) -> _NormalizedBox | None:
    """Run anti-Moire blur, CLAHE+unsharp, and adaptive Gaussian thresholding, merging packets."""
    denoised = cv2.GaussianBlur(work, (3, 3), 0.8)
    pkts, roi = _extract_packets_and_roi(denoised)
    acc_roi = _merge_results(acc, acc_roi, pkts, roi)
    if target_qrs > 0 and len(acc) >= target_qrs:
        return acc_roi

    # Stage 3: Uneven screen glare / low-contrast / soft focus -> CLAHE + unsharp mask.
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(denoised)
    blur = cv2.GaussianBlur(enhanced, (0, 0), 1.4)
    sharpened = cv2.addWeighted(enhanced, 1.65, blur, -0.65, 0)
    pkts, roi = _extract_packets_and_roi(sharpened)
    acc_roi = _merge_results(acc, acc_roi, pkts, roi)
    if target_qrs > 0 and len(acc) >= target_qrs:
        return acc_roi
    pkts, roi = _extract_packets_and_roi(sharpened, binarizer=zxingcpp.Binarizer.GlobalHistogram)
    acc_roi = _merge_results(acc, acc_roi, pkts, roi)
    if target_qrs > 0 and len(acc) >= target_qrs:
        return acc_roi

    # Stage 4: Severe local glare -> adaptive Gaussian thresholding.
    block = max(21, (min(enhanced.shape[:2]) // 24) | 1)
    thresh = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 6
    )
    pkts, roi = _extract_packets_and_roi(thresh)
    return _merge_results(acc, acc_roi, pkts, roi)


def _resize_max_dim(gray: np.ndarray, max_dim: float) -> np.ndarray:
    h, w = gray.shape[:2]
    scale = max_dim / float(max(h, w))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    return cv2.resize(gray, (nw, nh), interpolation=cv2.INTER_AREA)


def _to_gray(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 2:
        return frame
    if frame.ndim == 3 and frame.shape[2] == 1:
        return frame[:, :, 0]
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def _decode_packets_with_roi(
    frame: np.ndarray,
    *,
    expected_qrs: int = 1,
    probe_multi: bool = False,
) -> tuple[list[Packet], _NormalizedBox | None]:
    """Multi-stage resilient QR packet extraction returning packets and normalized QR ROI."""
    gray = _to_gray(frame)
    target_qrs = max(1, expected_qrs)
    acc: dict[_PacketKey, Packet] = {}
    acc_roi: _NormalizedBox | None = None

    # Stage 1: Direct fast path (handles crisp, rotated, and mildly skewed frames).
    pkts, roi = _extract_packets_and_roi(gray)
    acc_roi = _merge_results(acc, acc_roi, pkts, roi)
    if not probe_multi and len(acc) >= target_qrs:
        return list(acc.values()), acc_roi

    h, w = gray.shape[:2]
    long_side = max(h, w)

    # First-frame multi-QR probe: run one quick CLAHE/blur pass at working resolution to discover
    # any glare-hidden tiles in a multi-QR grid without paying full cascade cost on clean videos.
    if probe_multi and acc:
        probe_work = _resize_max_dim(gray, 1800.0) if long_side > 1920 else gray
        acc_roi = _run_recovery_stages(probe_work, acc, acc_roi, target_qrs=0)
        return list(acc.values()), acc_roi

    # Stage 2-4: Anti-Moire INTER_AREA downscale + blur + CLAHE + adaptive threshold.
    # For 1080p/4K frames, first try a higher-res 1800px cap so dense QR modules (e.g. v20) stay
    # resolvable before falling back to 900px for coarse close-up Moire fringes.
    if long_side > 1920:
        acc_roi = _run_recovery_stages(_resize_max_dim(gray, 1800.0), acc, acc_roi, target_qrs)
        if len(acc) >= target_qrs:
            return list(acc.values()), acc_roi
    elif long_side > 1440:
        acc_roi = _run_recovery_stages(gray, acc, acc_roi, target_qrs)
        if len(acc) >= target_qrs:
            return list(acc.values()), acc_roi

    work = _resize_max_dim(gray, 900.0) if long_side > 960 else gray
    acc_roi = _run_recovery_stages(work, acc, acc_roi, target_qrs)
    if len(acc) >= target_qrs:
        return list(acc.values()), acc_roi

    # Stage 5: Heavy blur / tiny QR -> upscale small images 2x cubic + Otsu.
    if long_side < 700:
        up = cv2.resize(gray, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
        _, otsu = cv2.threshold(up, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        pkts, roi = _extract_packets_and_roi(otsu)
        acc_roi = _merge_results(acc, acc_roi, pkts, roi)

    return list(acc.values()), acc_roi


def decode_packets_from_frame(frame: np.ndarray, *, expected_qrs: int = 1) -> list[Packet]:
    """Multi-stage resilient QR packet extraction handling perspective, Moire, blur, and glare."""
    pkts, _ = _decode_packets_with_roi(frame, expected_qrs=expected_qrs)
    return pkts


def _roi_thumb(frame: np.ndarray, roi: _NormalizedBox) -> np.ndarray | None:
    gray = _to_gray(frame)
    h, w = gray.shape[:2]
    x0 = max(0, min(w - 1, int(roi[0] * w)))
    y0 = max(0, min(h - 1, int(roi[1] * h)))
    x1 = max(x0 + 1, min(w, int(math.ceil(roi[2] * w))))
    y1 = max(y0 + 1, min(h, int(math.ceil(roi[3] * h))))
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
        return None
    return cv2.resize(crop, (96, 96), interpolation=cv2.INTER_AREA)


def _frames_nearly_identical(thumb_a: np.ndarray, thumb_b: np.ndarray) -> bool:
    """Compare 85th-percentile abs diff inside the tracked QR ROI, scaled to ROI contrast."""
    diff = cv2.absdiff(thumb_a, thumb_b)
    spread = float(np.percentile(thumb_b, 95) - np.percentile(thumb_b, 5))
    thresh = min(9.0, max(2.0, spread * 0.2))
    return float(np.percentile(diff, 85)) < thresh


def decode_videos(
    video_paths: list[Path],
    output_dir: Path,
    *,
    thorough: bool = False,
    verbose: bool = False,
) -> DecodeReport:
    """Decode one or more phone-captured QR stream videos into restored data tables."""
    if not video_paths:
        raise ValueError("At least one input video file is required.")
    for vp in video_paths:
        if not vp.is_file():
            raise FileNotFoundError(f"Video file not found: {vp}")

    t0 = time.perf_counter()
    collectors: dict[_StreamKey, MultiGenFecCollector] = {}
    failed_streams: set[_StreamKey] = set()
    last_error: str | None = None
    completed_collector: MultiGenFecCollector | None = None
    extracted_result: list[dict[str, Any]] | None = None

    frames_read = 0
    frames_skipped_dup = 0
    qr_decoded_frames = 0
    max_qrs_per_frame = 0

    for vpath in video_paths:
        if completed_collector is not None:
            break
        cap = cv2.VideoCapture(str(vpath))
        if not cap.isOpened():
            raise RuntimeError(f"Failed to open video file: {vpath}")
        try:
            last_roi: _NormalizedBox | None = None
            last_decoded_thumb: np.ndarray | None = None
            expected_qrs = 1
            probed_multi = False
            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                frames_read += 1

                if not thorough and last_roi is not None and last_decoded_thumb is not None:
                    cur_thumb = _roi_thumb(frame, last_roi)
                    if cur_thumb is not None and _frames_nearly_identical(cur_thumb, last_decoded_thumb):
                        frames_skipped_dup += 1
                        continue

                pkts, roi = _decode_packets_with_roi(
                    frame,
                    expected_qrs=expected_qrs,
                    probe_multi=not probed_multi,
                )
                if not pkts:
                    # Keep decoding subsequent frames (e.g. rolling shutter transition or motion blur).
                    last_roi = None
                    last_decoded_thumb = None
                    continue

                probed_multi = True
                qr_decoded_frames += 1
                if len(pkts) > expected_qrs:
                    expected_qrs = len(pkts)
                if len(pkts) > max_qrs_per_frame:
                    max_qrs_per_frame = len(pkts)

                # Only enable duplicate-frame skipping when a full grid set decoded cleanly;
                # partial decodes (e.g. rolling-shutter tear) must inspect the next frame.
                if not thorough and roi is not None and len(pkts) >= expected_qrs:
                    last_roi = roi
                    last_decoded_thumb = _roi_thumb(frame, roi)
                else:
                    last_roi = None
                    last_decoded_thumb = None

                for pkt in pkts:
                    if pkt.total_bytes > MAX_ARCHIVE_BYTES:
                        continue
                    stream_key: _StreamKey = (
                        pkt.session_id,
                        pkt.total_bytes,
                        pkt.num_gens,
                        pkt.block_size,
                    )
                    if stream_key in failed_streams:
                        continue
                    col = collectors.get(stream_key)
                    if col is None:
                        if len(collectors) >= _MAX_TRACKED_STREAMS:
                            evict_key = min(collectors, key=lambda k: collectors[k].accepted_count)
                            collectors.pop(evict_key, None)
                        col = MultiGenFecCollector(
                            session_id=pkt.session_id,
                            total_bytes=pkt.total_bytes,
                            num_gens=pkt.num_gens,
                            block_size=pkt.block_size,
                        )
                        collectors[stream_key] = col
                    added = col.add_symbol(pkt.gen_idx, pkt.gen_k, pkt.symbol_id, pkt.payload)
                    if added and verbose:
                        c_got, c_req = col.progress()
                        print(
                            f"  [frame {frames_read}] session={pkt.session_id:08x} "
                            f"gen={pkt.gen_idx + 1}/{pkt.num_gens} sym={pkt.symbol_id} "
                            f"({c_got}/{c_req})"
                        )
                    if col.is_complete():
                        try:
                            archive_bytes = col.reconstruct()
                            extracted_result = unpack_tables(archive_bytes, output_dir)
                        except ValueError as exc:
                            # Corrupted stream: quarantine it and keep scanning for valid streams.
                            last_error = str(exc)
                            if verbose:
                                print(f"  [frame {frames_read}] session={pkt.session_id:08x} rejected: {exc}")
                            failed_streams.add(stream_key)
                            collectors.pop(stream_key, None)
                            continue
                        completed_collector = col
                        break

                if completed_collector is not None:
                    break
        finally:
            cap.release()

    elapsed = time.perf_counter() - t0
    if completed_collector is not None and extracted_result is not None:
        got, req = completed_collector.progress()
        return DecodeReport(
            session_id=completed_collector.session_id,
            complete=True,
            frames_read=frames_read,
            frames_skipped_dup=frames_skipped_dup,
            qr_decoded_frames=qr_decoded_frames,
            valid_packets_accepted=completed_collector.accepted_count,
            duplicate_packets=completed_collector.duplicate_count,
            elapsed_sec=elapsed,
            collected_symbols=got,
            required_symbols=req,
            generation_status=completed_collector.generation_status(),
            extracted_files=extracted_result,
            max_qrs_per_frame=max_qrs_per_frame,
        )

    # Incomplete: return diagnostics for the best-progress session (if any).
    best = max(collectors.values(), key=lambda c: c.accepted_count) if collectors else None
    got, req = best.progress() if best is not None else (0, 0)
    return DecodeReport(
        session_id=best.session_id if best is not None else 0,
        complete=False,
        frames_read=frames_read,
        frames_skipped_dup=frames_skipped_dup,
        qr_decoded_frames=qr_decoded_frames,
        valid_packets_accepted=best.accepted_count if best is not None else 0,
        duplicate_packets=best.duplicate_count if best is not None else 0,
        elapsed_sec=elapsed,
        collected_symbols=got,
        required_symbols=req,
        generation_status=best.generation_status() if best is not None else [],
        extracted_files=[],
        last_error=last_error,
        max_qrs_per_frame=max_qrs_per_frame,
    )
