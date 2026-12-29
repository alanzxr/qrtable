"""qrtable: Extreme-compression optical multi-table transfer via animated QR HTML stream."""

from .archive import ArchiveReport, collect_input_files, pack_tables, unpack_tables
from .decoder import DecodeReport, decode_packets_from_frame, decode_videos
from .fec import MultiGenFecCollector, decode_generation, encode_stream, plan_generations
from .protocol import Packet, derive_session_id, pack_packet, unpack_packet
from .qr_render import (
    DEFAULT_GRID,
    PROFILES,
    QrStreamBundle,
    build_html_player,
    build_qr_stream,
    parse_grid,
    render_qr_grid_image,
    write_html_player,
)

__version__ = "0.1.0"
__all__ = [
    "ArchiveReport",
    "DEFAULT_GRID",
    "DecodeReport",
    "MultiGenFecCollector",
    "PROFILES",
    "Packet",
    "QrStreamBundle",
    "build_html_player",
    "build_qr_stream",
    "collect_input_files",
    "decode_generation",
    "decode_packets_from_frame",
    "decode_videos",
    "derive_session_id",
    "encode_stream",
    "pack_packet",
    "pack_tables",
    "parse_grid",
    "plan_generations",
    "render_qr_grid_image",
    "unpack_packet",
    "unpack_tables",
    "write_html_player",
]
