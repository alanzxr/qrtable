"""Compact self-describing binary packet framing with CRC32 integrity protection."""

from __future__ import annotations

import hashlib
import math
import struct
import zlib
from dataclasses import dataclass

from .fec import MAX_GEN_K

PACKET_MAGIC = b"QT"
PACKET_VERSION = 1
_HEADER_STRUCT = struct.Struct(">2sBIIHHBBH")
_CRC_STRUCT = struct.Struct(">I")
PACKET_OVERHEAD = _HEADER_STRUCT.size + _CRC_STRUCT.size  # 19 + 4 = 23 bytes


@dataclass(frozen=True)
class Packet:
    session_id: int
    total_bytes: int
    num_gens: int
    gen_idx: int
    gen_k: int
    symbol_id: int
    block_size: int
    payload: bytes


def derive_session_id(archive_bytes: bytes) -> int:
    """Deterministic 32-bit session identifier from archive SHA-256."""
    digest = hashlib.sha256(archive_bytes).digest()
    return int.from_bytes(digest[:4], "big")


def pack_packet(pkt: Packet) -> bytes:
    """Serialize Packet into bytes with 19-byte header and 4-byte CRC32 trailer."""
    if not (1 <= pkt.total_bytes <= 0xFFFFFFFF):
        raise ValueError(f"total_bytes must be in [1, 2^32 - 1], got {pkt.total_bytes}.")
    if not (1 <= pkt.num_gens <= 0xFFFF):
        raise ValueError(f"num_gens must be in [1, 65535], got {pkt.num_gens}.")
    if not (0 <= pkt.gen_idx < pkt.num_gens):
        raise ValueError(f"gen_idx {pkt.gen_idx} out of range for num_gens={pkt.num_gens}.")
    if not (1 <= pkt.gen_k <= MAX_GEN_K):
        raise ValueError(f"gen_k must be in [1, {MAX_GEN_K}], got {pkt.gen_k}.")
    if not (0 <= pkt.symbol_id <= 0xFF):
        raise ValueError(f"symbol_id must be in [0, 255], got {pkt.symbol_id}.")
    if not (16 <= pkt.block_size <= 0xFFFF):
        raise ValueError(f"block_size must be in [16, 65535], got {pkt.block_size}.")
    max_gens = max(1, math.ceil(pkt.total_bytes / pkt.block_size))
    if pkt.num_gens > max_gens:
        raise ValueError(
            f"num_gens {pkt.num_gens} exceeds total blocks {max_gens} for "
            f"total_bytes={pkt.total_bytes}, block_size={pkt.block_size}."
        )
    if len(pkt.payload) != pkt.block_size:
        raise ValueError(f"Payload length {len(pkt.payload)} != block_size {pkt.block_size}.")
    header = _HEADER_STRUCT.pack(
        PACKET_MAGIC,
        PACKET_VERSION,
        pkt.session_id & 0xFFFFFFFF,
        pkt.total_bytes,
        pkt.num_gens,
        pkt.gen_idx,
        pkt.gen_k,
        pkt.symbol_id,
        pkt.block_size,
    )
    body = header + pkt.payload
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return body + _CRC_STRUCT.pack(crc)


def unpack_packet(raw: bytes) -> Packet | None:
    """Parse and CRC-verify a binary QR packet; returns None if invalid or corrupted."""
    if len(raw) < PACKET_OVERHEAD + 16:
        return None
    magic, ver, session_id, total_bytes, num_gens, gen_idx, gen_k, symbol_id, block_size = (
        _HEADER_STRUCT.unpack_from(raw, 0)
    )
    if magic != PACKET_MAGIC or ver != PACKET_VERSION:
        return None
    if len(raw) != _HEADER_STRUCT.size + block_size + _CRC_STRUCT.size:
        return None
    if num_gens < 1 or gen_idx >= num_gens or not (1 <= gen_k <= MAX_GEN_K):
        return None
    if block_size < 16 or total_bytes == 0:
        return None
    if num_gens > max(1, math.ceil(total_bytes / block_size)):
        return None

    body = raw[: _HEADER_STRUCT.size + block_size]
    expected_crc = _CRC_STRUCT.unpack_from(raw, _HEADER_STRUCT.size + block_size)[0]
    actual_crc = zlib.crc32(body) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        return None

    payload = raw[_HEADER_STRUCT.size : _HEADER_STRUCT.size + block_size]
    return Packet(
        session_id=session_id,
        total_bytes=total_bytes,
        num_gens=num_gens,
        gen_idx=gen_idx,
        gen_k=gen_k,
        symbol_id=symbol_id,
        block_size=block_size,
        payload=payload,
    )
