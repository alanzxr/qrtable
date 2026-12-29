"""Lossless multi-table compression and verifiable QRTB archive packing/unpacking."""

from __future__ import annotations

import csv
import datetime as dt
import functools
import hashlib
import io
import json
import lzma
import math
import os
import re
import secrets
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import openpyxl
from openpyxl.cell.cell import ERROR_CODES
from openpyxl.utils.datetime import CALENDAR_WINDOWS_1900
import pyarrow as pa
import pyarrow.parquet as pq
import zstandard as zstd

ARCHIVE_MAGIC = b"QRTB"
ARCHIVE_VERSION = 1
_ARCHIVE_HDR = struct.Struct(">4sBBI32s")
MAX_ARCHIVE_INNER_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_BYTES = MAX_ARCHIVE_INNER_BYTES + _ARCHIVE_HDR.size

OUTER_STORE = 0
OUTER_LZMA = 1
OUTER_ZSTD = 2

_INT_RE = re.compile(r"^(?:0|-?[1-9][0-9]*)\Z")
_DEC_RE = re.compile(r"^(-?(?:0|[1-9][0-9]*))\.([0-9]+)\Z")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class TableEncodingReport:
    rel_path: str
    orig_bytes: int
    codec: str
    inner_bytes: int
    data_sha256: str


@dataclass(frozen=True)
class ArchiveReport:
    total_orig_bytes: int
    total_inner_bytes: int
    archive_bytes: int
    outer_codec: str
    compression_ratio: float
    tables: list[TableEncodingReport]


# ---------------------------------------------------------------------------
# Varint, ZigZag, and Bit-Packing Helpers
# ---------------------------------------------------------------------------


def _encode_uvarint(buf: bytearray, n: int) -> None:
    while n >= 0x80:
        buf.append((n & 0x7F) | 0x80)
        n >>= 7
    buf.append(n)


def _decode_uvarint(mv: memoryview, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    n = len(mv)
    while True:
        if pos >= n:
            raise ValueError("Truncated varint in archive stream.")
        b = mv[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _encode_svarint(buf: bytearray, n: int) -> None:
    zz = (n << 1) if n >= 0 else ((-n) << 1) - 1
    _encode_uvarint(buf, zz)


def _decode_svarint(mv: memoryview, pos: int) -> tuple[int, int]:
    zz, pos = _decode_uvarint(mv, pos)
    val = (zz >> 1) ^ -(zz & 1)
    return val, pos


def _encode_delta_ints(buf: bytearray, values: list[int]) -> None:
    prev = 0
    for v in values:
        _encode_svarint(buf, v - prev)
        prev = v


def _decode_delta_ints(mv: memoryview, pos: int, count: int) -> tuple[list[int], int]:
    out: list[int] = []
    prev = 0
    for _ in range(count):
        d, pos = _decode_svarint(mv, pos)
        prev += d
        out.append(prev)
    return out, pos


def _encode_str_list(buf: bytearray, items: list[str]) -> None:
    _encode_uvarint(buf, len(items))
    for s in items:
        b = s.encode("utf-8")
        _encode_uvarint(buf, len(b))
        buf.extend(b)


def _decode_str_list(mv: memoryview, pos: int) -> tuple[list[str], int]:
    count, pos = _decode_uvarint(mv, pos)
    n = len(mv)
    if count > n - pos:
        raise ValueError("String list count exceeds remaining payload bytes.")
    out: list[str] = []
    for _ in range(count):
        ln, pos = _decode_uvarint(mv, pos)
        if ln > n - pos:
            raise ValueError("Truncated string in archive stream.")
        out.append(bytes(mv[pos : pos + ln]).decode("utf-8"))
        pos += ln
    return out, pos


def _encode_index_stream(indices: list[int]) -> bytes:
    """Encode non-negative integer indices using best of direct uvarint vs RLE."""
    direct = bytearray()
    direct.append(0)  # mode 0 = direct uvarints
    for idx in indices:
        _encode_uvarint(direct, idx)

    rle = bytearray()
    rle.append(1)  # mode 1 = (value, run_len) pairs
    n = len(indices)
    i = 0
    while i < n:
        v = indices[i]
        j = i + 1
        while j < n and indices[j] == v:
            j += 1
        _encode_uvarint(rle, v)
        _encode_uvarint(rle, j - i)
        i = j

    return bytes(rle) if len(rle) < len(direct) else bytes(direct)


def _decode_index_stream(mv: memoryview, pos: int, n_items: int) -> tuple[list[int], int]:
    if pos >= len(mv):
        raise ValueError("Truncated index stream header.")
    mode = mv[pos]
    pos += 1
    out: list[int] = []
    if mode == 0:
        for _ in range(n_items):
            v, pos = _decode_uvarint(mv, pos)
            out.append(v)
    elif mode == 1:
        while len(out) < n_items:
            v, pos = _decode_uvarint(mv, pos)
            run, pos = _decode_uvarint(mv, pos)
            if run <= 0 or len(out) + run > n_items:
                raise ValueError("Corrupted RLE index stream length.")
            out.extend([v] * run)
    else:
        raise ValueError(f"Unknown index stream mode {mode}.")
    return out, pos


def _pack_bool_mask(flags: list[bool]) -> bytes:
    if not any(flags):
        return b"\x00"
    n = len(flags)
    out = bytearray(1 + (n + 7) // 8)
    out[0] = 1
    for i, f in enumerate(flags):
        if f:
            out[1 + (i >> 3)] |= 1 << (i & 7)
    return bytes(out)


def _unpack_bool_mask(mv: memoryview, pos: int, n_items: int) -> tuple[list[bool], int]:
    if pos >= len(mv):
        raise ValueError("Truncated boolean mask header.")
    present = mv[pos]
    pos += 1
    if present == 0:
        return [False] * n_items, pos
    if present != 1:
        raise ValueError(f"Unknown boolean mask mode {present}.")
    n_bytes = (n_items + 7) // 8
    if n_bytes > len(mv) - pos:
        raise ValueError("Truncated boolean mask payload.")
    raw = mv[pos : pos + n_bytes]
    pos += n_bytes
    flags = [bool(raw[i >> 3] & (1 << (i & 7))) for i in range(n_items)]
    return flags, pos


def _byte_stream_split_f64(values: list[float]) -> bytes:
    """Transpose IEEE-754 float64 bytes so sign/exponent/high-mantissa bytes cluster."""
    n = len(values)
    if n == 0:
        return b""
    raw = struct.pack(f"<{n}d", *values)
    out = bytearray(len(raw))
    for byte_idx in range(8):
        out[byte_idx * n : (byte_idx + 1) * n] = raw[byte_idx::8]
    return bytes(out)


def _byte_stream_unsplit_f64(blob: memoryview, n: int) -> list[float]:
    if n == 0:
        return []
    if len(blob) != n * 8:
        raise ValueError("Truncated float64 byte-stream-split payload.")
    raw = bytearray(n * 8)
    for byte_idx in range(8):
        raw[byte_idx::8] = blob[byte_idx * n : (byte_idx + 1) * n]
    return list(struct.unpack(f"<{n}d", raw))


# ---------------------------------------------------------------------------
# Canonical Table Data Digests (for 100% Faithful Verification)
# ---------------------------------------------------------------------------


def hash_csv_rows(rows: list[list[str]]) -> str:
    h = hashlib.sha256()
    h.update(f"csv:{len(rows)}\n".encode("ascii"))
    for row in rows:
        h.update(f"{len(row)}:".encode("ascii"))
        for cell in row:
            b = cell.encode("utf-8")
            h.update(f"{len(b)},".encode("ascii"))
            h.update(b)
    return h.hexdigest()


def _normalize_cell_for_hash(val: Any) -> tuple[str, bytes]:
    if val is None:
        return "N", b""
    if isinstance(val, bool):
        return "B", b"1" if val else b"0"
    if isinstance(val, int):
        return "I", str(val).encode("ascii")
    if isinstance(val, float):
        return "F", struct.pack("<d", val)
    if isinstance(val, dt.datetime):
        return "DT", val.isoformat().encode("ascii")
    if isinstance(val, dt.date):
        return "D", val.isoformat().encode("ascii")
    if isinstance(val, dt.time):
        return "T", val.isoformat().encode("ascii")
    return "S", str(val).encode("utf-8")


def hash_xlsx_sheets(sheets: list[tuple[str, list[list[Any]]]]) -> str:
    h = hashlib.sha256()
    h.update(f"xlsx:{len(sheets)}\n".encode("ascii"))
    for name, rows in sheets:
        nb = name.encode("utf-8")
        h.update(f"S{len(nb)}:".encode("ascii") + nb + f":{len(rows)}\n".encode("ascii"))
        for row in rows:
            h.update(f"R{len(row)}:".encode("ascii"))
            for cell in row:
                tag, raw = _normalize_cell_for_hash(cell)
                h.update(f"{tag}{len(raw)},".encode("ascii") + raw)
    return h.hexdigest()


def hash_arrow_table(table: pa.Table) -> str:
    h = hashlib.sha256()
    h.update(f"pq:{table.num_rows}:{table.num_columns}\n".encode("ascii"))
    h.update(table.schema.to_string().encode("utf-8"))
    for idx in range(table.num_columns):
        col_name = table.schema.field(idx).name
        col = table.column(idx)
        h.update(b"\x00" + col_name.encode("utf-8") + b"\x00")
        t = col.type
        if (
            pa.types.is_timestamp(t) or pa.types.is_time64(t) or pa.types.is_duration(t)
        ) and t.unit == "ns":
            # Cast nanosecond temporal arrays to int64 so hashing is pandas-independent and keeps ns precision.
            vals = col.cast(pa.int64()).to_pylist()
        else:
            vals = col.to_pylist()
        for val in vals:
            tag, raw = _normalize_cell_for_hash(val)
            h.update(f"{tag}{len(raw)},".encode("ascii") + raw)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Codec 1: COL_CSV (Lossless Columnar CSV / TSV)
# ---------------------------------------------------------------------------


def _encode_csv_column(col: list[str]) -> bytes:
    n = len(col)
    candidates: list[bytes] = []

    # Candidate A: Frequency-sorted dictionary + RLE/direct indices.
    counts: dict[str, int] = {}
    for v in col:
        counts[v] = counts.get(v, 0) + 1
    if len(counts) <= max(64, n // 2):
        vocab = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        vmap = {k: i for i, k in enumerate(vocab)}
        idxs = [vmap[v] for v in col]
        b = bytearray([0])  # col_mode 0 = dict
        _encode_str_list(b, vocab)
        b.extend(_encode_index_stream(idxs))
        candidates.append(bytes(b))

    # Candidate B: Canonical integer delta encoding.
    non_empty_ints: list[int] = []
    empty_flags: list[bool] = []
    all_int = True
    for v in col:
        if v == "":
            empty_flags.append(True)
        elif _INT_RE.match(v):
            iv = int(v)
            if _INT64_MIN <= iv <= _INT64_MAX:
                empty_flags.append(False)
                non_empty_ints.append(iv)
            else:
                all_int = False
                break
        else:
            all_int = False
            break
    if all_int and non_empty_ints:
        b = bytearray([1])  # col_mode 1 = int_delta
        b.extend(_pack_bool_mask(empty_flags))
        _encode_delta_ints(b, non_empty_ints)
        candidates.append(bytes(b))

    # Candidate C: Exact fixed-decimal delta encoding (preserving exact decimals/zeros).
    scale: int | None = None
    dec_ints: list[int] = []
    dec_empty: list[bool] = []
    all_dec = True
    for v in col:
        if v == "":
            dec_empty.append(True)
            continue
        m = _DEC_RE.match(v)
        if not m:
            all_dec = False
            break
        frac = m.group(2)
        if scale is None:
            scale = len(frac)
            if scale > 9:
                all_dec = False
                break
        elif len(frac) != scale:
            all_dec = False
            break
        neg = v.startswith("-")
        whole = int(m.group(1))
        scaled = abs(whole) * (10**scale) + int(frac)
        if neg:
            scaled = -scaled
        # Verify exact canonical round-trip (rejects "-0.00" ambiguity).
        sign_str = "-" if scaled < 0 else ""
        abs_s = abs(scaled)
        q, r = divmod(abs_s, 10**scale)
        if f"{sign_str}{q}.{r:0{scale}d}" != v or not (_INT64_MIN <= scaled <= _INT64_MAX):
            all_dec = False
            break
        dec_empty.append(False)
        dec_ints.append(scaled)
    if all_dec and scale is not None and dec_ints:
        b = bytearray([2, scale])  # col_mode 2 = fixed_dec_delta
        b.extend(_pack_bool_mask(dec_empty))
        _encode_delta_ints(b, dec_ints)
        candidates.append(bytes(b))

    # Candidate D: Raw columnar string list.
    raw_b = bytearray([3])  # col_mode 3 = raw_col
    _encode_str_list(raw_b, col)
    candidates.append(bytes(raw_b))

    return min(candidates, key=len)


def _decode_csv_column(mv: memoryview, pos: int, n_rows: int) -> tuple[list[str], int]:
    if pos >= len(mv):
        raise ValueError("Truncated CSV column codec header.")
    mode = mv[pos]
    pos += 1
    if mode == 0:
        vocab, pos = _decode_str_list(mv, pos)
        idxs, pos = _decode_index_stream(mv, pos, n_rows)
        return [vocab[i] for i in idxs], pos
    if mode == 1:
        empty_flags, pos = _unpack_bool_mask(mv, pos, n_rows)
        out: list[str] = []
        prev = 0
        for is_empty in empty_flags:
            if is_empty:
                out.append("")
            else:
                delta, pos = _decode_svarint(mv, pos)
                prev += delta
                out.append(str(prev))
        return out, pos
    if mode == 2:
        if pos >= len(mv):
            raise ValueError("Truncated fixed-decimal scale byte.")
        scale = mv[pos]
        pos += 1
        if not (1 <= scale <= 9):
            raise ValueError(f"Invalid fixed-decimal scale {scale}.")
        empty_flags, pos = _unpack_bool_mask(mv, pos, n_rows)
        pow10 = 10**scale
        out = []
        prev = 0
        for is_empty in empty_flags:
            if is_empty:
                out.append("")
            else:
                delta, pos = _decode_svarint(mv, pos)
                prev += delta
                sign_str = "-" if prev < 0 else ""
                q, r = divmod(abs(prev), pow10)
                out.append(f"{sign_str}{q}.{r:0{scale}d}")
        return out, pos
    if mode == 3:
        col, pos = _decode_str_list(mv, pos)
        if len(col) != n_rows:
            raise ValueError(f"CSV raw column length {len(col)} != expected rows {n_rows}.")
        return col, pos
    raise ValueError(f"Unknown CSV column codec mode {mode}.")


def _detect_csv_newline(text: str) -> str:
    """Detect row line ending outside quoted fields so embedded CRLF inside cells doesn't flip LF files."""
    in_quotes = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            if in_quotes and i + 1 < n and text[i + 1] == '"':
                i += 2
                continue
            in_quotes = not in_quotes
        elif ch == "\r" and not in_quotes:
            return "\r\n" if i + 1 < n and text[i + 1] == "\n" else "\r"
        elif ch == "\n" and not in_quotes:
            return "\n"
        i += 1
    if "\r\n" in text:
        return "\r\n"
    if "\r" in text and "\n" not in text:
        return "\r"
    return "\n"


def _parse_plain_tsv(text: str, newline: str) -> tuple[list[list[str]], bool] | None:
    """Parse standard unquoted TSV (preserving literal double-quotes verbatim)."""
    trailing_newline = text.endswith(newline)
    body = text[: -len(newline)] if trailing_newline else text
    if not body:
        return None
    lines = body.split(newline)
    rows: list[list[str]] = []
    for line in lines:
        if "\n" in line or "\r" in line:
            return None
        rows.append(line.split("\t"))
    if len(rows) < 2:
        return None
    n_cols = len(rows[0])
    if n_cols == 0 or any(len(r) != n_cols for r in rows):
        return None
    return rows, trailing_newline


def encode_col_csv(raw_bytes: bytes, delimiter: str) -> tuple[bytes, dict[str, Any], str] | None:
    """Encode rectangular UTF-8 CSV/TSV into columnar binary format; returns None if not suitable."""
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    try:
        text = raw_bytes[3:].decode("utf-8") if has_bom else raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None

    quoting = "minimal"
    trailing_newline = True
    rows: list[list[str]] | None = None

    if delimiter == "\t":
        # Prefer standard unquoted TSV (IANA text/tab-separated-values) so literal quotes are untouched.
        first_nl = text.find("\n")
        tsv_nl = "\r\n" if first_nl > 0 and text[first_nl - 1] == "\r" else "\n"
        parsed = _parse_plain_tsv(text, tsv_nl)
        if parsed is not None:
            rows, trailing_newline = parsed
            newline = tsv_nl
            quoting = "none"

    if rows is None:
        newline = _detect_csv_newline(text)
        trailing_newline = text.endswith(newline)
        try:
            # strict=True rejects malformed unescaped quotes instead of silently stripping them.
            rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True))
        except csv.Error:
            return None
        if len(rows) < 2:
            return None
        n_cols = len(rows[0])
        if n_cols == 0 or any(len(r) != n_cols for r in rows):
            return None

    headers = rows[0]
    data_rows = rows[1:]
    n_data = len(data_rows)
    n_cols = len(headers)

    buf = bytearray()
    _encode_uvarint(buf, n_data)
    _encode_str_list(buf, headers)
    for c in range(n_cols):
        col_vals = [data_rows[r][c] for r in range(n_data)]
        buf.extend(_encode_csv_column(col_vals))

    meta = {
        "delimiter": delimiter,
        "newline": newline,
        "bom": has_bom,
        "quoting": quoting,
        "trailingNewline": trailing_newline,
    }
    return bytes(buf), meta, hash_csv_rows(rows)


def decode_col_csv(payload: bytes, meta: dict[str, Any]) -> tuple[bytes, str]:
    newline = meta.get("newline", "\n")
    delimiter = meta.get("delimiter", ",")
    quoting = meta.get("quoting", "minimal")
    trailing_newline = bool(meta.get("trailingNewline", True))

    mv = memoryview(payload)
    pos = 0
    n_data, pos = _decode_uvarint(mv, pos)
    headers, pos = _decode_str_list(mv, pos)
    n_cols = len(headers)
    if n_cols == 0:
        raise ValueError("CSV payload has zero columns.")
    cols: list[list[str]] = []
    for _ in range(n_cols):
        col, pos = _decode_csv_column(mv, pos, n_data)
        cols.append(col)
    if pos != len(mv):
        raise ValueError("Trailing bytes in col_csv payload.")

    rows: list[list[str]] = [headers]
    for r in range(n_data):
        rows.append([cols[c][r] for c in range(n_cols)])

    if quoting == "none":
        text_out = newline.join(delimiter.join(r) for r in rows)
        if trailing_newline:
            text_out += newline
        out_bytes = text_out.encode("utf-8")
    else:
        sio = io.StringIO()
        writer = csv.writer(sio, delimiter=delimiter, lineterminator=newline)
        writer.writerows(rows)
        text_out = sio.getvalue()
        if not trailing_newline and text_out.endswith(newline):
            text_out = text_out[: -len(newline)]
        out_bytes = text_out.encode("utf-8")
    if meta.get("bom"):
        out_bytes = b"\xef\xbb\xbf" + out_bytes
    return out_bytes, hash_csv_rows(rows)


# ---------------------------------------------------------------------------
# Codec 2: XLSX_COL (Typed Columnar Multi-Sheet Excel) & ZIP_SOLID
# ---------------------------------------------------------------------------

_XLSX_TAG_NONE = 0
_XLSX_TAG_STR = 1
_XLSX_TAG_INT = 2
_XLSX_TAG_FLOAT = 3
_XLSX_TAG_BOOL_F = 4
_XLSX_TAG_BOOL_T = 5
_XLSX_TAG_DATETIME = 6
_XLSX_TAG_DATE = 7
_XLSX_TAG_TIME = 8


def _read_xlsx_sheets(raw_bytes: bytes) -> list[tuple[str, list[list[Any]]]]:
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=False)
    sheets: list[tuple[str, list[list[Any]]]] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            ws.reset_dimensions()
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            # Trim completely empty trailing rows and trailing columns so geometry matches
            # _extract_lossless_xlsx_sheets even when cleared/empty trailing cells exist.
            while rows and all(v is None for v in rows[-1]):
                rows.pop()
            max_cols = 0
            for r in rows:
                for idx in range(len(r) - 1, -1, -1):
                    if r[idx] is not None:
                        if idx + 1 > max_cols:
                            max_cols = idx + 1
                        break
            norm_rows = [
                r[:max_cols] + [None] * (max_cols - len(r)) if len(r) < max_cols else r[:max_cols]
                for r in rows
            ]
            sheets.append((name, norm_rows))
    finally:
        wb.close()
    return sheets


_XLSX_DISALLOWED_PART_PREFIXES = (
    "xl/charts/",
    "xl/drawings/",
    "xl/media/",
    "xl/tables/",
    "xl/pivottables/",
    "xl/pivotcache/",
    "xl/externallinks/",
    "xl/ctrlprops/",
    "xl/activex/",
    "xl/embeddings/",
    "customxml/",
)
_XLSX_DISALLOWED_PART_SUBSTRINGS = ("comments", "vbaproject", "threadedcomments")


@functools.lru_cache(maxsize=1)
def _xlsx_default_styles() -> tuple[list[Any], list[Any], list[Any], list[Any], list[Any]]:
    buf = io.BytesIO()
    openpyxl.Workbook().save(buf)
    ref = openpyxl.load_workbook(io.BytesIO(buf.getvalue()), data_only=False)
    try:
        return (
            list(ref._fonts),
            list(ref._fills),
            list(ref._borders),
            list(ref._alignments),
            list(ref._protections),
        )
    finally:
        ref.close()


def _xlsx_number_roundtrips(val: int | float) -> bool:
    """Verify openpyxl's %.16g XML serialization preserves exact Python numeric type and value."""
    if isinstance(val, int) and not isinstance(val, bool):
        if not (_INT64_MIN <= val <= _INT64_MAX):
            return False
        return ("%.16g" % val) == str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return False
        s = "%.16g" % val
        if "." not in s and "e" not in s and "E" not in s:
            return False
        return struct.pack("<d", float(s)) == struct.pack("<d", val)
    return True


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xlsx_has_cached_formula_values(raw_bytes: bytes) -> bool:
    """Return True if workbook contains disallowed parts, rich-text runs, or cached formula <v>."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        for info in zf.infolist():
            lname = info.filename.lower()
            if any(lname.startswith(pref) for pref in _XLSX_DISALLOWED_PART_PREFIXES):
                return True
            if any(sub in lname for sub in _XLSX_DISALLOWED_PART_SUBSTRINGS):
                return True
            if lname == "xl/sharedstrings.xml":
                root = ET.fromstring(zf.read(info))
                if any(_xml_local(e.tag) in ("r", "rPr") for e in root.iter()):
                    return True
            if lname.startswith("xl/worksheets/") and lname.endswith(".xml"):
                root = ET.fromstring(zf.read(info))
                for elem in root.iter():
                    tag = _xml_local(elem.tag)
                    if tag == "is":
                        if any(_xml_local(sub.tag) in ("r", "rPr") for sub in elem.iter()):
                            return True
                    elif tag == "c":
                        has_f = any(_xml_local(ch.tag) == "f" for ch in elem)
                        has_v = any(_xml_local(ch.tag) == "v" and (ch.text or "") != "" for ch in elem)
                        if has_f and has_v:
                            return True
    return False


def _extract_lossless_xlsx_sheets(raw_bytes: bytes) -> list[tuple[str, list[list[Any]]]] | None:
    """Validate lossless xlsx_col preconditions and extract sheets preserving date vs datetime."""
    if _xlsx_has_cached_formula_values(raw_bytes):
        return None
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=False, data_only=False)
    try:
        if wb.iso_dates or wb.epoch != CALENDAR_WINDOWS_1900:
            return None
        if wb.chartsheets or wb.defined_names:
            return None
        def_fonts, def_fills, def_borders, def_aligns, def_prots = _xlsx_default_styles()
        if (
            list(wb._fonts) != def_fonts
            or list(wb._fills) != def_fills
            or list(wb._borders) != def_borders
            or list(wb._alignments) != def_aligns
            or list(wb._protections) != def_prots
        ):
            return None
        sheets: list[tuple[str, list[list[Any]]]] = []
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                return None
            if (
                ws.protection.sheet
                or ws.sheet_properties.tabColor is not None
                or ws.merged_cells.ranges
                or ws.data_validations.dataValidation
                or ws.conditional_formatting
                or ws.tables
                or ws.auto_filter.ref is not None
                or ws.freeze_panes is not None
            ):
                return None
            if any(sv.rightToLeft or sv.showGridLines is False for sv in ws.views.sheetView):
                return None
            if any(dim.hidden or dim.width is not None for dim in ws.column_dimensions.values()):
                return None
            if any(dim.hidden or dim.height is not None for dim in ws.row_dimensions.values()):
                return None
            date_coords: set[tuple[int, int]] = set()
            for cell in ws._cells.values():
                if cell.comment is not None or cell.hyperlink is not None:
                    return None
                val = cell.value
                if isinstance(val, (int, float)) and not isinstance(val, bool) and not _xlsx_number_roundtrips(val):
                    return None
                # openpyxl write_only coerces "" -> None and normalizes \r -> \n; fall back to zip_solid.
                if isinstance(val, str) and (val == "" or "\r" in val):
                    return None
                # Literal strings starting with '=' or matching Excel error tokens change type on append().
                if (
                    cell.data_type in ("s", "inlineStr", "str")
                    and isinstance(val, str)
                    and (val.startswith("=") or val in ERROR_CODES)
                ):
                    return None
                if isinstance(val, dt.datetime):
                    if (
                        cell.number_format == "yyyy-mm-dd"
                        and (val.hour, val.minute, val.second, val.microsecond) == (0, 0, 0, 0)
                    ):
                        date_coords.add((cell.row, cell.column))
                    elif cell.number_format != "yyyy-mm-dd h:mm:ss":
                        return None
                elif isinstance(val, dt.date):
                    return None
                elif isinstance(val, dt.time):
                    if cell.number_format != "h:mm:ss":
                        return None
                elif cell.number_format not in ("General", None):
                    return None

            non_empty = [(r, c) for (r, c), cell in ws._cells.items() if cell.value is not None]
            if not non_empty:
                sheets.append((ws.title, []))
                continue
            max_row = max(r for r, _ in non_empty)
            max_col = max(c for _, c in non_empty)
            rows: list[list[Any]] = []
            for r_idx in range(1, max_row + 1):
                row_vals: list[Any] = []
                for c_idx in range(1, max_col + 1):
                    cell = ws._cells.get((r_idx, c_idx))
                    if cell is None:
                        row_vals.append(None)
                    else:
                        val = cell.value
                        if (r_idx, c_idx) in date_coords and isinstance(val, dt.datetime):
                            val = val.date()
                        row_vals.append(val)
                rows.append(row_vals)
            sheets.append((ws.title, rows))
        return sheets
    finally:
        wb.close()


def encode_xlsx_col(raw_bytes: bytes) -> tuple[bytes, str]:
    sheets = _extract_lossless_xlsx_sheets(raw_bytes)
    if sheets is None:
        raise ValueError("Workbook contains formatting, cached formula values, or features requiring zip_solid.")
    buf = bytearray()
    _encode_uvarint(buf, len(sheets))
    for name, rows in sheets:
        nb = name.encode("utf-8")
        _encode_uvarint(buf, len(nb))
        buf.extend(nb)
        n_rows = len(rows)
        n_cols = len(rows[0]) if rows else 0
        _encode_uvarint(buf, n_rows)
        _encode_uvarint(buf, n_cols)
        for c in range(n_cols):
            tags: list[int] = []
            strs: list[str] = []
            ints: list[int] = []
            floats: list[float] = []
            dts: list[str] = []
            dates: list[int] = []
            times: list[str] = []
            for r in range(n_rows):
                v = rows[r][c]
                if v is None:
                    tags.append(_XLSX_TAG_NONE)
                elif isinstance(v, bool):
                    tags.append(_XLSX_TAG_BOOL_T if v else _XLSX_TAG_BOOL_F)
                elif isinstance(v, int):
                    tags.append(_XLSX_TAG_INT)
                    ints.append(v)
                elif isinstance(v, float):
                    tags.append(_XLSX_TAG_FLOAT)
                    floats.append(v)
                elif isinstance(v, dt.datetime):
                    tags.append(_XLSX_TAG_DATETIME)
                    dts.append(v.isoformat())
                elif isinstance(v, dt.date):
                    tags.append(_XLSX_TAG_DATE)
                    dates.append(v.toordinal())
                elif isinstance(v, dt.time):
                    tags.append(_XLSX_TAG_TIME)
                    times.append(v.isoformat())
                elif isinstance(v, str):
                    tags.append(_XLSX_TAG_STR)
                    strs.append(v)
                else:
                    raise TypeError(f"Unsupported XLSX cell type for xlsx_col: {type(v).__name__}")

            buf.extend(_encode_index_stream(tags))
            if strs:
                buf.extend(_encode_csv_column(strs))
            if ints:
                _encode_delta_ints(buf, ints)
            if floats:
                buf.extend(_byte_stream_split_f64(floats))
            if dts:
                _encode_str_list(buf, dts)
            if dates:
                _encode_delta_ints(buf, dates)
            if times:
                _encode_str_list(buf, times)

    return bytes(buf), hash_xlsx_sheets(_read_xlsx_sheets(raw_bytes))


def decode_xlsx_col(payload: bytes) -> tuple[bytes, str]:
    mv = memoryview(payload)
    n_mv = len(mv)
    pos = 0
    n_sheets, pos = _decode_uvarint(mv, pos)
    if n_sheets == 0:
        raise ValueError("XLSX payload has zero sheets.")

    wb = openpyxl.Workbook(write_only=True)
    saved = False
    try:
        for _ in range(n_sheets):
            nlen, pos = _decode_uvarint(mv, pos)
            if nlen > n_mv - pos:
                raise ValueError("Truncated XLSX sheet name.")
            name = bytes(mv[pos : pos + nlen]).decode("utf-8")
            pos += nlen
            n_rows, pos = _decode_uvarint(mv, pos)
            n_cols, pos = _decode_uvarint(mv, pos)

            cols: list[list[Any]] = []
            for _ in range(n_cols):
                tags, pos = _decode_index_stream(mv, pos, n_rows)
                n_str = tags.count(_XLSX_TAG_STR)
                n_int = tags.count(_XLSX_TAG_INT)
                n_flt = tags.count(_XLSX_TAG_FLOAT)
                n_dt = tags.count(_XLSX_TAG_DATETIME)
                n_date = tags.count(_XLSX_TAG_DATE)
                n_time = tags.count(_XLSX_TAG_TIME)

                strs: list[str] = []
                if n_str:
                    strs, pos = _decode_csv_column(mv, pos, n_str)
                ints: list[int] = []
                if n_int:
                    ints, pos = _decode_delta_ints(mv, pos, n_int)
                floats: list[float] = []
                if n_flt:
                    if n_flt * 8 > n_mv - pos:
                        raise ValueError("Truncated XLSX float column.")
                    floats = _byte_stream_unsplit_f64(mv[pos : pos + n_flt * 8], n_flt)
                    pos += n_flt * 8
                dts: list[str] = []
                if n_dt:
                    dts, pos = _decode_str_list(mv, pos)
                    if len(dts) != n_dt:
                        raise ValueError("XLSX datetime list length mismatch.")
                dates: list[int] = []
                if n_date:
                    dates, pos = _decode_delta_ints(mv, pos, n_date)
                times: list[str] = []
                if n_time:
                    times, pos = _decode_str_list(mv, pos)
                    if len(times) != n_time:
                        raise ValueError("XLSX time list length mismatch.")

                i_s = i_i = i_f = i_dt = i_d = i_t = 0
                col_vals: list[Any] = []
                for t in tags:
                    if t == _XLSX_TAG_NONE:
                        col_vals.append(None)
                    elif t == _XLSX_TAG_BOOL_F:
                        col_vals.append(False)
                    elif t == _XLSX_TAG_BOOL_T:
                        col_vals.append(True)
                    elif t == _XLSX_TAG_STR:
                        col_vals.append(strs[i_s])
                        i_s += 1
                    elif t == _XLSX_TAG_INT:
                        col_vals.append(ints[i_i])
                        i_i += 1
                    elif t == _XLSX_TAG_FLOAT:
                        col_vals.append(floats[i_f])
                        i_f += 1
                    elif t == _XLSX_TAG_DATETIME:
                        col_vals.append(dt.datetime.fromisoformat(dts[i_dt]))
                        i_dt += 1
                    elif t == _XLSX_TAG_DATE:
                        col_vals.append(dt.date.fromordinal(dates[i_d]))
                        i_d += 1
                    elif t == _XLSX_TAG_TIME:
                        col_vals.append(dt.time.fromisoformat(times[i_t]))
                        i_t += 1
                    else:
                        raise ValueError(f"Unknown XLSX cell tag {t}.")
                cols.append(col_vals)

            ws = wb.create_sheet(title=name)
            for r in range(n_rows):
                ws.append([cols[c][r] for c in range(n_cols)])

        if pos != n_mv:
            raise ValueError("Trailing bytes in xlsx_col payload.")

        out_buf = io.BytesIO()
        wb.save(out_buf)
        saved = True
        out_bytes = out_buf.getvalue()
        return out_bytes, hash_xlsx_sheets(_read_xlsx_sheets(out_bytes))
    finally:
        if not saved:
            for ws in wb.worksheets:
                if getattr(ws, "_writer", None) is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                    try:
                        ws._writer.cleanup()
                    except Exception:
                        pass


def hash_zip_entries(entries: list[tuple[str, bytes]]) -> str:
    """Canonical SHA-256 over ordered (filename, uncompressed_bytes) pairs inside a ZIP container."""
    h = hashlib.sha256()
    h.update(f"zip:{len(entries)}\n".encode("ascii"))
    for fname, data in entries:
        nb = fname.encode("utf-8")
        h.update(f"{len(nb)}:".encode("ascii") + nb + f":{len(data)}\n".encode("ascii"))
        h.update(data)
    return h.hexdigest()


def encode_zip_solid(raw_bytes: bytes) -> tuple[bytes, str]:
    """Strip Deflate compression from a ZIP/XLSX container so solid LZMA2/Zstd crushes XML."""
    buf = bytearray()
    entries: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        infos = zf.infolist()
        _encode_uvarint(buf, len(infos))
        for info in infos:
            nb = info.filename.encode("utf-8")
            data = zf.read(info)
            entries.append((info.filename, data))
            _encode_uvarint(buf, len(nb))
            buf.extend(nb)
            _encode_uvarint(buf, len(data))
            buf.extend(data)
    return bytes(buf), hash_zip_entries(entries)


def decode_zip_solid(payload: bytes) -> tuple[bytes, str]:
    mv = memoryview(payload)
    pos = 0
    count, pos = _decode_uvarint(mv, pos)
    if count > len(mv) - pos:
        raise ValueError("zip_solid entry count exceeds remaining payload bytes.")
    entries: list[tuple[str, bytes]] = []
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for _ in range(count):
            nlen, pos = _decode_uvarint(mv, pos)
            if pos + nlen > len(mv):
                raise ValueError("Truncated zip_solid entry name.")
            fname = bytes(mv[pos : pos + nlen]).decode("utf-8")
            pos += nlen
            dlen, pos = _decode_uvarint(mv, pos)
            if pos + dlen > len(mv):
                raise ValueError("Truncated zip_solid entry data.")
            data = bytes(mv[pos : pos + dlen])
            pos += dlen
            entries.append((fname, data))
            zf.writestr(fname, data)
    if pos != len(mv):
        raise ValueError("Trailing bytes in zip_solid payload.")
    return out.getvalue(), hash_zip_entries(entries)


# ---------------------------------------------------------------------------
# Codec 3: PARQUET_NONE (Uncompressed Dictionary+ByteSplit Parquet for Solid LZMA2)
# ---------------------------------------------------------------------------


def _byte_stream_split_columns(schema: pa.Schema) -> list[str]:
    """Select only Arrow column types supported by Parquet BYTE_STREAM_SPLIT."""
    cols: list[str] = []
    for field in schema:
        t = field.type
        if (
            pa.types.is_float32(t)
            or pa.types.is_float64(t)
            or pa.types.is_int32(t)
            or pa.types.is_int64(t)
            or pa.types.is_fixed_size_binary(t)
        ):
            cols.append(field.name)
    return cols


def _contains_ns_temporal(dtype: pa.DataType) -> bool:
    if (
        pa.types.is_timestamp(dtype)
        or pa.types.is_time64(dtype)
        or pa.types.is_duration(dtype)
    ) and dtype.unit == "ns":
        return True
    if pa.types.is_dictionary(dtype):
        return _contains_ns_temporal(dtype.value_type)
    if pa.types.is_nested(dtype):
        return any(_contains_ns_temporal(dtype.field(i).type) for i in range(dtype.num_fields))
    return False


def encode_parquet_uncompressed(raw_bytes: bytes) -> tuple[bytes, str]:
    table = pq.read_table(io.BytesIO(raw_bytes))
    for field in table.schema:
        t = field.type
        if (pa.types.is_nested(t) or pa.types.is_dictionary(t)) and _contains_ns_temporal(t):
            raise ValueError("Nested or dictionary nanosecond temporal Parquet columns require raw fallback.")
    sink = pa.BufferOutputStream()
    bss_cols = _byte_stream_split_columns(table.schema)
    pq.write_table(
        table,
        sink,
        compression="NONE",
        use_dictionary=True,
        data_page_version="2.0",
        use_byte_stream_split=bss_cols if bss_cols else False,
    )
    return sink.getvalue().to_pybytes(), hash_arrow_table(table)


def decode_parquet_uncompressed(payload: bytes) -> tuple[bytes, str]:
    try:
        table = pq.read_table(io.BytesIO(payload))
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink, compression="zstd", compression_level=9, use_dictionary=True)
        return sink.getvalue().to_pybytes(), hash_arrow_table(table)
    except (pa.ArrowException, OverflowError) as exc:
        raise ValueError(f"Corrupted parquet_none payload: {exc}") from exc


# ---------------------------------------------------------------------------
# Outer Compression Race & Multi-Table Archive API
# ---------------------------------------------------------------------------


def _probe_compressed_size(blob: bytes) -> int:
    """Fast LZMA probe to compare candidate inner representations before solid packing."""
    return len(lzma.compress(blob, format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA2, "preset": 4}]))


_LZMA2_MAX_DICT_SIZE = 32 * 1024 * 1024


def _lzma2_dict_size(inner_len: int) -> int:
    return min(_LZMA2_MAX_DICT_SIZE, max(64 * 1024, inner_len))


def _compress_outer_extreme(inner_blob: bytes) -> tuple[int, bytes]:
    """Race LZMA2 (PRESET_EXTREME) vs Zstd (level=22 ultra) vs store; pick strictly smallest."""
    dict_size = _lzma2_dict_size(len(inner_blob))
    lzma_bytes = lzma.compress(
        inner_blob,
        format=lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME, "dict_size": dict_size}],
    )
    cctx = zstd.ZstdCompressor(level=22)
    zstd_bytes = cctx.compress(inner_blob)

    candidates = [
        (OUTER_STORE, inner_blob),
        (OUTER_LZMA, lzma_bytes),
        (OUTER_ZSTD, zstd_bytes),
    ]
    return min(candidates, key=lambda item: len(item[1]))


def _decompress_outer(outer_codec: int, body: bytes, expected_inner_len: int | None = None) -> bytes:
    if expected_inner_len is not None and expected_inner_len > MAX_ARCHIVE_INNER_BYTES:
        raise ValueError(
            f"Archive decompressed size {expected_inner_len} exceeds safety limit {MAX_ARCHIVE_INNER_BYTES}."
        )
    limit = expected_inner_len if expected_inner_len is not None else MAX_ARCHIVE_INNER_BYTES

    if outer_codec == OUTER_STORE:
        if len(body) > limit:
            raise ValueError("Archive payload exceeds expected length.")
        return body
    if outer_codec == OUTER_LZMA:
        dict_size = (
            _lzma2_dict_size(expected_inner_len)
            if expected_inner_len is not None
            else _LZMA2_MAX_DICT_SIZE
        )
        try:
            decomp = lzma.LZMADecompressor(
                format=lzma.FORMAT_RAW,
                filters=[{"id": lzma.FILTER_LZMA2, "dict_size": dict_size}],
            )
            out = decomp.decompress(body, max_length=limit + 1)
        except lzma.LZMAError as exc:
            raise ValueError(f"Corrupted LZMA2 archive stream: {exc}") from exc
        if len(out) > limit or not decomp.eof:
            raise ValueError("LZMA2 stream exceeds expected length or is truncated.")
        return out
    if outer_codec == OUTER_ZSTD:
        dctx = zstd.ZstdDecompressor()
        try:
            with dctx.stream_reader(io.BytesIO(body)) as reader:
                chunks: list[bytes] = []
                total = 0
                while True:
                    to_read = min(1024 * 1024, (limit + 1) - total)
                    if to_read <= 0:
                        break
                    chunk = reader.read(to_read)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > limit:
                    raise ValueError("Zstd stream exceeds expected length.")
                return b"".join(chunks)
        except zstd.ZstdError as exc:
            raise ValueError(f"Corrupted Zstd archive stream: {exc}") from exc
    raise ValueError(f"Unknown outer codec id {outer_codec}.")


def _sanitize_rel_path(rel_path: str) -> PurePosixPath:
    if PureWindowsPath(rel_path).drive:
        raise ValueError(f'Unsafe relative path in archive: "{rel_path}".')
    p = PurePosixPath(rel_path.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise ValueError(f'Unsafe relative path in archive: "{rel_path}".')
    return p


def _path_ancestors(rel_path: str) -> list[str]:
    parts = PurePosixPath(rel_path).parts
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _validate_no_path_conflicts(clean_paths: list[str]) -> None:
    seen: set[str] = set()
    dir_prefixes: set[str] = set()
    for p in clean_paths:
        folded = p.casefold()
        if folded in seen:
            raise ValueError(f'Duplicate archive path "{p}".')
        seen.add(folded)
        dir_prefixes.update(anc.casefold() for anc in _path_ancestors(p))
    for p in clean_paths:
        if p.casefold() in dir_prefixes:
            raise ValueError(f'Archive path conflict: "{p}" is both a file and a directory prefix.')


def _choose_best_table_encoding(rel_path: str, raw_bytes: bytes) -> tuple[str, bytes, dict[str, Any], str]:
    """Pick the smallest lossless representation for a single file."""
    ext = Path(rel_path).suffix.lower()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    # Each candidate: (codec_name, inner_bytes, meta, data_sha256)
    candidates: list[tuple[str, bytes, dict[str, Any], str]] = [("raw", raw_bytes, {}, raw_sha)]

    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        try:
            res = encode_col_csv(raw_bytes, delim)
            if res is not None:
                col_bytes, meta, data_sha = res
                candidates.append(("col_csv", col_bytes, meta, data_sha))
        except Exception:
            pass
    elif ext == ".xlsx":
        try:
            col_bytes, data_sha = encode_xlsx_col(raw_bytes)
            candidates.append(("xlsx_col", col_bytes, {}, data_sha))
        except Exception:
            pass
        try:
            zip_bytes, zip_sha = encode_zip_solid(raw_bytes)
            candidates.append(("zip_solid", zip_bytes, {}, zip_sha))
        except Exception:
            pass
    elif ext == ".parquet":
        try:
            pq_bytes, data_sha = encode_parquet_uncompressed(raw_bytes)
            candidates.append(("parquet_none", pq_bytes, {}, data_sha))
        except Exception:
            pass

    if len(candidates) == 1:
        return candidates[0]
    return min(candidates, key=lambda c: _probe_compressed_size(c[1]))


def pack_tables(input_files: list[tuple[str, Path]]) -> tuple[bytes, ArchiveReport]:
    """Pack one or more table files into an extremely compressed verifiable QRTB archive."""
    if not input_files:
        raise ValueError("At least one input file is required.")

    clean_pairs: list[tuple[str, Path]] = [
        (str(_sanitize_rel_path(rel_path)), disk_path) for rel_path, disk_path in input_files
    ]
    _validate_no_path_conflicts([rel for rel, _ in clean_pairs])

    manifest_entries: list[dict[str, Any]] = []
    payload_parts: list[bytes] = []
    reports: list[TableEncodingReport] = []
    total_orig = 0

    for clean_rel, disk_path in clean_pairs:
        raw_bytes = disk_path.read_bytes()
        total_orig += len(raw_bytes)
        codec, inner_bytes, meta, data_sha = _choose_best_table_encoding(clean_rel, raw_bytes)

        manifest_entries.append(
            {
                "path": clean_rel,
                "codec": codec,
                "origSize": len(raw_bytes),
                "payloadLen": len(inner_bytes),
                "dataSha256": data_sha,
                "meta": meta,
            }
        )
        payload_parts.append(inner_bytes)
        reports.append(
            TableEncodingReport(
                rel_path=clean_rel,
                orig_bytes=len(raw_bytes),
                codec=codec,
                inner_bytes=len(inner_bytes),
                data_sha256=data_sha,
            )
        )

    manifest_bytes = json.dumps(
        {"files": manifest_entries}, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    inner_blob = struct.pack(">I", len(manifest_bytes)) + manifest_bytes + b"".join(payload_parts)
    if len(inner_blob) > MAX_ARCHIVE_INNER_BYTES:
        raise ValueError(
            f"Archive uncompressed inner size {len(inner_blob)} exceeds safety limit "
            f"{MAX_ARCHIVE_INNER_BYTES}."
        )
    inner_sha = hashlib.sha256(inner_blob).digest()

    outer_codec, compressed_body = _compress_outer_extreme(inner_blob)
    archive = _ARCHIVE_HDR.pack(ARCHIVE_MAGIC, ARCHIVE_VERSION, outer_codec, len(inner_blob), inner_sha) + compressed_body

    outer_name = {OUTER_STORE: "store", OUTER_LZMA: "lzma2-extreme", OUTER_ZSTD: "zstd-22"}[outer_codec]
    ratio = total_orig / len(archive) if len(archive) else 1.0
    return archive, ArchiveReport(
        total_orig_bytes=total_orig,
        total_inner_bytes=len(inner_blob),
        archive_bytes=len(archive),
        outer_codec=outer_name,
        compression_ratio=ratio,
        tables=reports,
    )


def unpack_tables(archive_bytes: bytes, output_dir: Path) -> list[dict[str, Any]]:
    """Verify and unpack all tables from a QRTB archive into output_dir."""
    if len(archive_bytes) < _ARCHIVE_HDR.size:
        raise ValueError("Archive too short.")
    magic, ver, outer_codec, expected_inner_len, expected_sha = _ARCHIVE_HDR.unpack_from(archive_bytes, 0)
    if magic != ARCHIVE_MAGIC or ver != ARCHIVE_VERSION:
        raise ValueError("Invalid QRTB archive magic or unsupported version.")

    inner_blob = _decompress_outer(outer_codec, archive_bytes[_ARCHIVE_HDR.size :], expected_inner_len)
    if len(inner_blob) != expected_inner_len:
        raise ValueError("Decompressed archive length mismatch.")
    if hashlib.sha256(inner_blob).digest() != expected_sha:
        raise ValueError("Global archive SHA-256 verification failed.")

    if len(inner_blob) < 4:
        raise ValueError("Corrupted archive: missing manifest header.")
    manifest_len = struct.unpack_from(">I", inner_blob, 0)[0]
    if 4 + manifest_len > len(inner_blob):
        raise ValueError("Corrupted archive: manifest length out of bounds.")
    manifest = json.loads(inner_blob[4 : 4 + manifest_len].decode("utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise ValueError("Corrupted archive: invalid manifest structure.")
    cursor = 4 + manifest_len

    out_root = output_dir.resolve()
    staged: list[tuple[Path, bytes, dict[str, Any]]] = []
    clean_paths: list[str] = []

    for entry in manifest["files"]:
        raw_path = entry["path"]
        codec = entry["codec"]
        expected_data_sha = entry["dataSha256"]
        plen = entry["payloadLen"]
        clean_rel = _sanitize_rel_path(raw_path)
        clean_paths.append(str(clean_rel))
        parent_dir = (out_root / Path(*clean_rel.parts[:-1])).resolve()
        if parent_dir != out_root and out_root not in parent_dir.parents:
            raise ValueError(f'Path traversal blocked for "{raw_path}".')
        target = parent_dir / clean_rel.name

        if not isinstance(plen, int) or isinstance(plen, bool) or plen < 0 or cursor + plen > len(inner_blob):
            raise ValueError(f'Invalid payload length {plen} for "{clean_rel}".')
        payload = inner_blob[cursor : cursor + plen]
        cursor += plen

        if codec == "raw":
            restored_bytes = payload
            actual_sha = hashlib.sha256(restored_bytes).hexdigest()
        elif codec == "col_csv":
            restored_bytes, actual_sha = decode_col_csv(payload, entry.get("meta", {}))
        elif codec == "xlsx_col":
            restored_bytes, actual_sha = decode_xlsx_col(payload)
        elif codec == "zip_solid":
            restored_bytes, actual_sha = decode_zip_solid(payload)
        elif codec == "parquet_none":
            restored_bytes, actual_sha = decode_parquet_uncompressed(payload)
        else:
            raise ValueError(f'Unsupported table codec "{codec}".')

        if actual_sha != expected_data_sha:
            raise ValueError(f'Data integrity SHA-256 mismatch for "{clean_rel}".')

        staged.append(
            (
                target,
                restored_bytes,
                {
                    "path": str(clean_rel),
                    "outputPath": str(target),
                    "codec": codec,
                    "restoredBytes": len(restored_bytes),
                    "dataSha256": actual_sha,
                },
            )
        )

    if cursor != len(inner_blob):
        raise ValueError("Corrupted archive: trailing bytes after manifest payloads.")

    _validate_no_path_conflicts(clean_paths)

    if out_root.exists() and not out_root.is_dir():
        raise FileExistsError(f"Output path exists and is not a directory: {out_root}")
    for target, _, _ in staged:
        if not target.is_symlink() and target.is_dir():
            raise IsADirectoryError(f"Target output path is an existing directory: {target}")
        anc = target.parent
        while anc != out_root and out_root in anc.parents:
            if (anc.exists() or anc.is_symlink()) and not anc.is_dir():
                raise FileExistsError(f"Cannot create parent directory; file exists at: {anc}")
            anc = anc.parent

    out_root.mkdir(parents=True, exist_ok=True)
    extracted: list[dict[str, Any]] = []
    for target, restored_bytes, meta_rec in staged:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / f".qrtable_tmp_{secrets.token_hex(6)}"
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            with os.fdopen(fd, "wb") as tf:
                tf.write(restored_bytes)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        extracted.append(meta_rec)

    return extracted


def _disambiguate_path(
    rp: Path,
    used_names: set[str],
    used_dir_prefixes: set[str],
    *,
    is_dir: bool = False,
) -> str:
    """Build a unique, case-insensitive conflict-free relative archive path."""
    blocked = used_names | used_dir_prefixes

    def _conflicts(cand: str) -> bool:
        if cand.casefold() in blocked:
            return True
        return any(anc.casefold() in used_names for anc in _path_ancestors(cand))

    parts = [p for p in rp.parts if p and p not in ("/", "\\") and not p.endswith(":")]
    if not parts:
        base = "dir" if is_dir else "file"
    else:
        for depth in range(1, len(parts) + 1):
            cand = "/".join(parts[-depth:])
            if not _conflicts(cand):
                return cand
        # Fall back to flat leaf name so the suffix loop never inherits a conflicting ancestor dir.
        base = parts[-1]

    stem = base
    suffix = ""
    if not is_dir:
        suffix = PurePosixPath(base).suffix
        if suffix:
            stem = base[: -len(suffix)]
    idx = 2
    while True:
        cand = f"{stem}_{idx}{suffix}"
        if not _conflicts(cand):
            return cand
        idx += 1


def collect_input_files(paths: list[Path]) -> list[tuple[str, Path]]:
    """Expand files and directories into (relative_archive_path, disk_path) pairs."""
    collected: list[tuple[str, Path]] = []
    used_names: set[str] = set()
    used_dir_prefixes: set[str] = set()
    seen_disk_paths: set[Path] = set()

    for p in paths:
        rp = p.resolve()
        if not rp.exists():
            raise FileNotFoundError(f"Input path does not exist: {p}")
        if rp.is_dir():
            base = _disambiguate_path(rp, used_names, used_dir_prefixes, is_dir=True)
            used_dir_prefixes.add(base.casefold())
            used_dir_prefixes.update(anc.casefold() for anc in _path_ancestors(base))
            for child in sorted(rp.rglob("*")):
                if not child.is_file():
                    continue
                rel_parts = child.relative_to(rp).parts
                # Skip hidden files and anything inside hidden subdirectories (.git, .venv, etc.).
                if any(part.startswith(".") for part in rel_parts):
                    continue
                resolved_child = child.resolve()
                if resolved_child in seen_disk_paths:
                    continue
                seen_disk_paths.add(resolved_child)
                rel = f"{base}/{'/'.join(rel_parts)}"
                rel_fold = rel.casefold()
                if rel_fold in used_names or rel_fold in used_dir_prefixes or any(
                    anc.casefold() in used_names for anc in _path_ancestors(rel)
                ):
                    rel = _disambiguate_path(resolved_child, used_names, used_dir_prefixes, is_dir=False)
                used_names.add(rel.casefold())
                used_dir_prefixes.update(anc.casefold() for anc in _path_ancestors(rel))
                collected.append((rel, resolved_child))
        else:
            if rp in seen_disk_paths:
                continue
            seen_disk_paths.add(rp)
            name = _disambiguate_path(rp, used_names, used_dir_prefixes, is_dir=False)
            used_names.add(name.casefold())
            used_dir_prefixes.update(anc.casefold() for anc in _path_ancestors(name))
            collected.append((name, rp))
    return collected
