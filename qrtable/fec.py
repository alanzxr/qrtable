"""Exact MDS GF(256) Cauchy Fountain Erasure Coding for resilient QR video transfer.

Properties:
- Operates over GF(2^8) with primitive polynomial 0x11D (x^8 + x^4 + x^3 + x^2 + 1).
- Partitions payload into balanced generations of K <= 96 source blocks each.
- Systematic symbols: symbol_id in [0, K - 1].
- Cauchy parity symbols: symbol_id in [K, 255], with coefficient
      C[r, j] = inv(r ^ (255 - j))
  Since r in [0, 255 - K] and (255 - j) in [256 - K, 255] are strictly disjoint
  for every 1 <= K <= 255, every K x K subset of systematic + Cauchy parity rows
  is mathematically guaranteed invertible (1.00x MDS optimal, zero overhead).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

MAX_GEN_K = 96
MAX_SYMBOL_ID = 255


def _build_gf256_tables() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    exp = np.zeros(512, dtype=np.uint8)
    log = np.full(256, -1, dtype=np.int16)
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    exp[255:510] = exp[0:255]
    exp[510] = exp[0]
    exp[511] = exp[1]

    inv = np.zeros(256, dtype=np.uint8)
    for a in range(1, 256):
        inv[a] = exp[255 - int(log[a])]

    mul = np.zeros((256, 256), dtype=np.uint8)
    for a in range(1, 256):
        la = int(log[a])
        for b in range(1, 256):
            mul[a, b] = exp[la + int(log[b])]

    return exp, log, inv, mul


_EXP, _LOG, _INV, _MUL = _build_gf256_tables()


def gf_cauchy_row(k: int, symbol_id: int) -> np.ndarray:
    """Return length-k GF(256) encoding vector for symbol_id in [0, 255]."""
    if not (1 <= k <= MAX_SYMBOL_ID):
        raise ValueError(f"Generation size k must be in [1, 255], got {k}.")
    if not (0 <= symbol_id <= MAX_SYMBOL_ID):
        raise ValueError(f"symbol_id must be in [0, 255], got {symbol_id}.")
    if symbol_id < k:
        row = np.zeros(k, dtype=np.uint8)
        row[symbol_id] = 1
        return row
    r = symbol_id - k
    y = np.arange(255, 255 - k, -1, dtype=np.uint8)
    xor_vals = np.bitwise_xor(np.uint8(r), y)
    return _INV[xor_vals]


def plan_generations(total_bytes: int, block_size: int, max_k: int = MAX_GEN_K) -> list[int]:
    """Compute balanced generation sizes K_0..K_{G-1} covering total_bytes."""
    if total_bytes < 0:
        raise ValueError("total_bytes must be non-negative.")
    if block_size < 16:
        raise ValueError("block_size must be at least 16 bytes.")
    if not (1 <= max_k <= MAX_GEN_K):
        raise ValueError(f"max_k must be in [1, {MAX_GEN_K}].")
    total_blocks = max(1, math.ceil(total_bytes / block_size))
    num_gens = max(1, math.ceil(total_blocks / max_k))
    base, rem = divmod(total_blocks, num_gens)
    return [base + (1 if g < rem else 0) for g in range(num_gens)]


@dataclass(frozen=True)
class FecSymbol:
    gen_idx: int
    gen_k: int
    symbol_id: int
    payload: bytes


def encode_generation_symbol(source_blocks: np.ndarray, symbol_id: int) -> bytes:
    """Encode one systematic or Cauchy parity block from source_blocks of shape (K, block_size)."""
    k, block_size = source_blocks.shape
    if symbol_id < k:
        return source_blocks[symbol_id].tobytes()
    coeffs = gf_cauchy_row(k, symbol_id)
    out = np.zeros(block_size, dtype=np.uint8)
    for j in range(k):
        c = int(coeffs[j])
        if c:
            out ^= _MUL[c, source_blocks[j]]
    return out.tobytes()


def encode_stream(
    data: bytes,
    *,
    block_size: int = 420,
    redundancy: float = 1.8,
    max_k: int = MAX_GEN_K,
) -> tuple[list[int], list[FecSymbol]]:
    """Encode data into interleaved systematic + Cauchy parity symbols across generations.

    Interleaving across generations ensures a phone recording any contiguous window
    fills all generations evenly.
    """
    gen_ks = plan_generations(len(data), block_size, max_k=max_k)
    total_blocks = sum(gen_ks)
    padded_len = total_blocks * block_size
    padded = data + b"\x00" * (padded_len - len(data))
    all_blocks = np.frombuffer(padded, dtype=np.uint8).reshape((total_blocks, block_size))

    gen_blocks: list[np.ndarray] = []
    offset = 0
    for k in gen_ks:
        gen_blocks.append(all_blocks[offset : offset + k])
        offset += k

    eff_red = max(1.0, float(redundancy))
    gen_symbol_counts = [
        min(MAX_SYMBOL_ID + 1, max(k, math.ceil(k * eff_red))) for k in gen_ks
    ]
    max_rounds = max(gen_symbol_counts)

    symbols: list[FecSymbol] = []
    # Phase 1: interleaved systematic blocks, then interleaved Cauchy parity blocks.
    max_k_actual = max(gen_ks)
    for sym_id in range(max_k_actual):
        for g, k in enumerate(gen_ks):
            if sym_id < k:
                symbols.append(
                    FecSymbol(
                        gen_idx=g,
                        gen_k=k,
                        symbol_id=sym_id,
                        payload=gen_blocks[g][sym_id].tobytes(),
                    )
                )

    for sym_id in range(1, max_rounds):
        for g, k in enumerate(gen_ks):
            if sym_id >= k and sym_id < gen_symbol_counts[g]:
                symbols.append(
                    FecSymbol(
                        gen_idx=g,
                        gen_k=k,
                        symbol_id=sym_id,
                        payload=encode_generation_symbol(gen_blocks[g], sym_id),
                    )
                )

    return gen_ks, symbols


def decode_generation(
    k: int,
    block_size: int,
    received: dict[int, bytes],
) -> bytes:
    """Recover exact K * block_size bytes from any K distinct valid symbols in GF(256)."""
    if len(received) < k:
        raise ValueError(f"Need at least {k} distinct symbols to decode generation, got {len(received)}.")

    # Fast path: all systematic blocks 0..k-1 received directly.
    if all(i in received for i in range(k)):
        return b"".join(received[i] for i in range(k))

    # Select K symbols, preferring systematic symbols first for faster elimination.
    sys_ids = sorted(sid for sid in received if sid < k)
    par_ids = sorted(sid for sid in received if sid >= k)
    chosen_ids = (sys_ids + par_ids)[:k]

    A = np.zeros((k, k), dtype=np.uint8)
    Y = np.zeros((k, block_size), dtype=np.uint8)
    for row_idx, sid in enumerate(chosen_ids):
        A[row_idx] = gf_cauchy_row(k, sid)
        blk = received[sid]
        if len(blk) != block_size:
            raise ValueError(f"Symbol {sid} length {len(blk)} != expected block_size {block_size}.")
        Y[row_idx] = np.frombuffer(blk, dtype=np.uint8)

    # Gauss-Jordan elimination over GF(256).
    for col in range(k):
        pivot_row = -1
        for r in range(col, k):
            if A[r, col] != 0:
                pivot_row = r
                break
        if pivot_row == -1:
            raise ValueError("Singular GF(256) matrix (should be impossible for Cauchy MDS).")
        if pivot_row != col:
            A[[col, pivot_row]] = A[[pivot_row, col]]
            Y[[col, pivot_row]] = Y[[pivot_row, col]]

        piv_val = int(A[col, col])
        if piv_val != 1:
            inv_p = int(_INV[piv_val])
            A[col] = _MUL[inv_p, A[col]]
            Y[col] = _MUL[inv_p, Y[col]]

        piv_a = A[col]
        piv_y = Y[col]
        for r in range(k):
            if r == col:
                continue
            factor = int(A[r, col])
            if factor:
                A[r] ^= _MUL[factor, piv_a]
                Y[r] ^= _MUL[factor, piv_y]

    return Y.tobytes()


class MultiGenFecCollector:
    """Stateful incremental decoder collecting packets across generations until complete."""

    def __init__(self, session_id: int, total_bytes: int, num_gens: int, block_size: int) -> None:
        self.session_id = session_id
        self.total_bytes = total_bytes
        self.num_gens = num_gens
        self.block_size = block_size
        self.gen_ks: dict[int, int] = {}
        self.received: dict[int, dict[int, bytes]] = {}
        self.duplicate_count = 0
        self.accepted_count = 0

    def add_symbol(self, gen_idx: int, gen_k: int, symbol_id: int, payload: bytes) -> bool:
        """Add a validated symbol; returns True if it was newly needed."""
        if not (0 <= gen_idx < self.num_gens):
            return False
        if not (1 <= gen_k <= MAX_GEN_K):
            return False
        if not (0 <= symbol_id <= MAX_SYMBOL_ID):
            return False
        if len(payload) != self.block_size:
            return False
        prev_k = self.gen_ks.get(gen_idx)
        if prev_k is not None and prev_k != gen_k:
            return False
        self.gen_ks[gen_idx] = gen_k
        bucket = self.received.setdefault(gen_idx, {})
        if symbol_id in bucket or len(bucket) >= gen_k:
            self.duplicate_count += 1
            return False
        bucket[symbol_id] = payload
        self.accepted_count += 1
        return True

    def is_complete(self) -> bool:
        if len(self.gen_ks) < self.num_gens:
            return False
        if sum(self.gen_ks.values()) * self.block_size < self.total_bytes:
            return False
        return all(len(self.received.get(g, ())) >= self.gen_ks[g] for g in range(self.num_gens))

    def progress(self) -> tuple[int, int]:
        """Return (collected_symbols, required_symbols_lower_bound)."""
        collected = sum(
            min(len(self.received.get(g, ())), self.gen_ks[g])
            if g in self.gen_ks
            else len(self.received.get(g, ()))
            for g in range(self.num_gens)
        )
        if len(self.gen_ks) == self.num_gens:
            required = sum(self.gen_ks.values())
        else:
            required = max(1, math.ceil(self.total_bytes / self.block_size))
        return collected, required

    def generation_status(self) -> list[tuple[int, int, int | None]]:
        """Return list of (gen_idx, collected_count, gen_k_or_None)."""
        return [(g, len(self.received.get(g, ())), self.gen_ks.get(g)) for g in range(self.num_gens)]

    def reconstruct(self) -> bytes:
        if not self.is_complete():
            collected, required = self.progress()
            raise ValueError(
                f"Incomplete capture: collected {collected}/{required} required symbols across "
                f"{self.num_gens} generations."
            )
        chunks = [
            decode_generation(self.gen_ks[g], self.block_size, self.received[g])
            for g in range(self.num_gens)
        ]
        return b"".join(chunks)[: self.total_bytes]
