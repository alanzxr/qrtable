# qrtable

[English](#english) · [中文](#中文)

---

## English

Lossless multi-table optical transfer for air-gapped environments: compress tables into a solid archive, render a zero-dependency offline multi-QR HTML stream player, and recover verified files from phone screen-capture video.

Supports `.csv`, `.tsv`, `.parquet`, `.xlsx`, and arbitrary raw files—individually or as mixed files and directories.

![qrtable Architecture Overview](qrtable_poster.svg)

### How It Works

1. **Lossless Solid Archive** (`qrtable/archive.py`) — Per-table format codecs (`col_csv`, `xlsx_col`, `zip_solid`, `parquet_none`, with `raw` fallback) followed by a solid outer compression race (`LZMA2-Extreme` vs `Zstd-22` vs `Store`) and global + per-table SHA-256 digests.
2. **GF(256) Cauchy MDS Erasure Coding** (`qrtable/fec.py`, `qrtable/protocol.py`) — Balanced generations ($K \le 96$) over $\mathrm{GF}(2^8)$ (`0x11D`) with cross-generation interleaving, 19 B self-describing packet headers, and 4 B CRC32. Any $K$ distinct symbols per generation recover 100%, allowing capture to start or stop mid-loop.
3. **Offline Multi-QR HTML Player** (`qrtable/qr_render.py`) — ISO 18004 byte-mode bitgrids embedded with `zlib` and decoded via `DecompressionStream('deflate')`. Defaults to a **`5×3`** grid (15 QR codes per screen, ideal for 16:9 displays), supports custom grids up to **`8×8`** (e.g. `1x1`, `2x2`, `3x2`, `4x3`, `5x3`, `6x4`), auto-fits smaller streams, and snaps modules to integer physical pixels.
4. **Resilient Phone-Video Decoder** (`qrtable/decoder.py`) — Contrast-adaptive ROI frame deduplication, multi-QR parallel decoding with anti-Moiré / CLAHE / adaptive-threshold recovery (`zxing-cpp`), multi-clip & multi-profile stream isolation, GF(256) solve, and SHA-256 verified atomic extraction.

### Requirements & Installation

- Python `>= 3.12` (`uv` or `pip`)
- Modern browser supporting `DecompressionStream('deflate')` (Chrome 80+, Edge 80+, Firefox 113+, Safari 16.4+)

```bash
uv sync
# or:
python3 -m venv .venv && source .venv/bin/activate && pip install -e .
```

### Quick Start

```bash
# 1. Estimate compressed size and playback time (optional)
uv run qrtable inspect tables/

# 2. Generate the offline HTML player (default 5x3 grid = 15 QRs/screen; up to 8x8 via --grid or live in UI)
uv run qrtable encode tables/ -o player.html --profile robust --grid 5x3

# 3. Open player.html in a browser and record the screen at 30/60fps on your phone
#    Hotkeys: Space pause/resume · R restart · F zen fullscreen · UI controls for grid/FPS/scale/brightness

# 4. Decode and verify restored tables (supports merging multiple clips; --thorough disables dedup skipping)
uv run qrtable decode phone_capture.mp4 -o restored/
uv run qrtable decode clip1.mov clip2.mov -o restored/ -v
```

### Capture Profiles

| Profile | Scenario | `block_size` | QR ECC | Default FPS | FEC Redundancy |
| --- | --- | ---: | :---: | ---: | ---: |
| `ultra` | Small screen / low light / heavy hand shake | `220 B` | `Q` | `5 FPS` | `2.2x` |
| `robust` *(default)* | Everyday handheld capture | `380 B` | `M` | `6 FPS` | `2.0x` |
| `balanced` | Steady desktop close-up | `520 B` | `L` | `8 FPS` | `1.8x` |
| `fast` | HD/4K display + tripod or screen recording | `780 B` | `L` | `10 FPS` | `1.6x` |

### CLI Reference

```text
qrtable inspect <files_or_dirs...> [--profile {ultra,robust,balanced,fast}] [--grid CxR]
                                   [--block-size N] [--ecc {L,M,Q,H}] [--fps N] [--redundancy F]

qrtable encode  <files_or_dirs...> [-o output.html] [--profile {ultra,robust,balanced,fast}] [--grid CxR]
                                   [--block-size N] [--ecc {L,M,Q,H}] [--fps N] [--redundancy F]

qrtable decode  <videos...> [-o output_dir] [--thorough] [-v|--verbose]
```

---

## 中文

面向物理隔离（Air-Gapped）环境的极限压缩多数据表光学传输工具：将多个数据表无损压缩后生成零依赖离线多码 HTML 播放器，通过手机拍屏录像抗损解码并完成 SHA-256 校验还原。

支持 `.csv`、`.tsv`、`.parquet`、`.xlsx` 及任意原始文件，支持单文件或多文件/目录混合打包。

![qrtable 原理总览](qrtable_poster_zh.svg)

### 工作原理

1. **无损固实归档**（`qrtable/archive.py`）— 逐表竞选列式/无损预处理（`col_csv`、`xlsx_col`、`zip_solid`、`parquet_none`，始终以 `raw` 兜底），固实拼接后在 `LZMA2-Extreme` / `Zstd-22` / `Store` 间竞速，并写入全局与逐表 SHA-256 摘要。
2. **GF(256) 柯西 MDS 纠删码**（`qrtable/fec.py`、`qrtable/protocol.py`）— 基于 $\mathrm{GF}(2^8)$（`0x11D`）柯西矩阵均衡分代（$K \le 96$）与跨代交织，配合 19 B 自描述帧头与 4 B CRC32；单代收齐任意 $K$ 帧即可 100% 还原，支持中途任意起停录像。
3. **离线多码 HTML 播放器**（`qrtable/qr_render.py`）— ISO 18004 字节模式点阵以 `zlib` 内嵌并由浏览器 `DecompressionStream('deflate')` 解压。默认 **`5×3`** 阵列（每屏 15 码，契合 16:9 宽屏），支持自定义最高 **`8×8`**（内置 `1×1` / `2×1` / `2×2` / `3×2` / `4×3` / `5×3` / `6×4` 实时切换），小文件自动适配布局并严格对齐整数物理像素。
4. **抗损手机录像解码**（`qrtable/decoder.py`）— ROI 对比度自适应跳帧、单帧多码并行识别与抗摩尔纹/CLAHE/自适应阈值恢复（`zxing-cpp`）、多段录像与不同 `--profile` 自动分流、GF(256) 消元及 SHA-256 校验原子落盘。

### 环境要求与安装

- Python `>= 3.12`，推荐 [`uv`](https://docs.astral.sh/uv/)（也支持 `pip`）
- 播放离线 HTML 需支持 `DecompressionStream('deflate')` 的现代浏览器（Chrome 80+、Edge 80+、Firefox 113+、Safari 16.4+）

```bash
uv sync
# 或：
python3 -m venv .venv && source .venv/bin/activate && pip install -e .
```

### 快速上手

```bash
# 1. 预估压缩体积与拍屏时长（可选）
uv run qrtable inspect tables/

# 2. 生成零依赖离线 HTML 播放器（默认 5x3 同屏 15 码，--grid 支持最高 8x8，也可在页面实时切换）
uv run qrtable encode tables/ -o player.html --profile robust --grid 5x3

# 3. 浏览器打开 player.html，用手机 30/60fps 拍屏录像
#    快捷键：Space 暂停/继续 · R 重头播放 · F 纯净全屏 · 控件切换阵列/帧率/缩放/白底亮度

# 4. 解码并校验还原（支持多段录像合并补齐；--thorough 关闭去重跳帧）
uv run qrtable decode phone_capture.mp4 -o restored/
uv run qrtable decode clip1.mov clip2.mov -o restored/ -v
```

### 拍屏预设参数（Profile）

| 预设 | 适用场景 | `block_size` | QR ECC | 默认帧率 | FEC 冗余 |
| --- | --- | ---: | :---: | ---: | ---: |
| `ultra` | 小屏幕 / 弱光 / 较大幅度手持抖动 | `220 B` | `Q` | `5 FPS` | `2.2x` |
| `robust` *(默认)* | 日常手持拍屏 | `380 B` | `M` | `6 FPS` | `2.0x` |
| `balanced` | 桌面近距离稳定拍摄 | `520 B` | `L` | `8 FPS` | `1.8x` |
| `fast` | 高清/4K 大屏 + 支架 / 录屏 | `780 B` | `L` | `10 FPS` | `1.6x` |

### 命令行参考

```text
qrtable inspect <输入文件或目录...> [--profile {ultra,robust,balanced,fast}] [--grid CxR]
                                   [--block-size N] [--ecc {L,M,Q,H}] [--fps N] [--redundancy F]

qrtable encode  <输入文件或目录...> [-o 输出HTML路径] [--profile {ultra,robust,balanced,fast}] [--grid CxR]
                                   [--block-size N] [--ecc {L,M,Q,H}] [--fps N] [--redundancy F]

qrtable decode  <视频文件...> [-o 输出目录] [--thorough] [-v|--verbose]
```
