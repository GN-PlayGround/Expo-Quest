"""Pure-Python QR Code generator (ISO/IEC 18004, Byte mode, ECC Level M, Versions 1-6).

Generates crisp, standards-compliant SVG QR codes without external dependencies.
"""

from __future__ import annotations

# Version specs for ECC Level M:
# version: (size, total_data_bytes, num_blocks, ec_bytes_per_block, alignment_centers)
_VERSION_SPECS: dict[int, tuple[int, int, int, int, list[int]]] = {
    1: (21, 16, 1, 10, []),
    2: (25, 28, 1, 16, [6, 18]),
    3: (29, 44, 1, 26, [6, 22]),
    4: (33, 64, 2, 18, [6, 26]),
    5: (37, 86, 2, 24, [6, 30]),
    6: (41, 108, 4, 16, [6, 34]),
}

# Precompute GF(256) exp and log tables with primitive polynomial 0x11D.
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for j, a in enumerate(poly):
            for k, b in enumerate(factor):
                nxt[j + k] ^= _gf_mul(a, b)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


def _select_version(byte_len: int) -> int:
    for version, (_, total_data, _, _, _) in _VERSION_SPECS.items():
        # Byte mode header: 4 bits mode + 8 bits count = 12 bits; +4 bits terminator -> 2 bytes overhead
        if byte_len + 2 <= total_data:
            return version
    raise ValueError(f"Payload too long ({byte_len} bytes) for QR versions 1-6")


def _encode_data_codewords(payload: bytes, version: int) -> list[int]:
    _, total_data, _, _, _ = _VERSION_SPECS[version]
    bits: list[int] = []

    def push_bits(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    # Mode indicator: Byte mode = 0100
    push_bits(0b0100, 4)
    # Character count indicator (8 bits for versions 1-9)
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    capacity_bits = total_data * 8
    terminator = min(4, capacity_bits - len(bits))
    bits.extend([0] * terminator)

    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: list[int] = []
    for i in range(0, len(bits), 8):
        val = 0
        for bit in bits[i : i + 8]:
            val = (val << 1) | bit
        codewords.append(val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data:
        codewords.append(pad_bytes[pad_idx])
        pad_idx ^= 1

    return codewords


def _build_interleaved_bits(codewords: list[int], version: int) -> list[int]:
    _, total_data, num_blocks, ec_per_block, _ = _VERSION_SPECS[version]
    base_len = total_data // num_blocks
    extra = total_data % num_blocks

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for b in range(num_blocks):
        block_len = base_len + (1 if b >= num_blocks - extra else 0)
        block = codewords[offset : offset + block_len]
        offset += block_len
        data_blocks.append(block)
        ec_blocks.append(_rs_remainder(block, ec_per_block))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for block in data_blocks:
            if i < len(block):
                interleaved.append(block[i])
    for i in range(ec_per_block):
        for block in ec_blocks:
            interleaved.append(block[i])

    bits: list[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            bits.append((cw >> shift) & 1)
    return bits


def _init_matrix(version: int) -> tuple[list[list[int | None]], list[list[bool]]]:
    size, _, _, _, align_centers = _VERSION_SPECS[version]
    matrix: list[list[int | None]] = [[None] * size for _ in range(size)]
    reserved: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_reserved(r: int, c: int, val: int) -> None:
        matrix[r][c] = val
        reserved[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    is_dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_reserved(r, c, 1 if is_dark else 0)
                else:
                    set_reserved(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns
    for r_center in align_centers:
        for c_center in align_centers:
            if reserved[r_center][c_center]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    is_dark = max(abs(dr), abs(dc)) != 1
                    set_reserved(r_center + dr, c_center + dc, 1 if is_dark else 0)

    # Timing patterns
    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            set_reserved(6, i, bit)
        if not reserved[i][6]:
            set_reserved(i, 6, bit)

    # Dark module
    set_reserved(size - 8, 8, 1)

    # Reserve format info areas (filled after masking)
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
    for i in range(size - 7, size):
        reserved[i][8] = True

    return matrix, reserved


def _place_data_bits(
    matrix: list[list[int | None]],
    reserved: list[list[bool]],
    bits: list[int],
) -> None:
    size = len(matrix)
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    val = bits[bit_idx] if bit_idx < len(bits) else 0
                    matrix[row][c] = val
                    bit_idx += 1
        upward = not upward
        col -= 2


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    if mask_id == 7:
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0
    raise ValueError(mask_id)


def _format_bits_for_mask(mask_id: int) -> int:
    # ECC Level M = 00
    data = (0b00 << 3) | mask_id
    rem = data << 10
    gen = 0b10100110111
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= gen << (shift - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _apply_format_info(matrix: list[list[int]], mask_id: int) -> None:
    size = len(matrix)
    fmt = _format_bits_for_mask(mask_id)

    def bit(pos: int) -> int:
        return (fmt >> pos) & 1

    # Top-left
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5),
        (8, 7), (8, 8), (7, 8),
        (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for idx, (r, c) in enumerate(coords_a):
        matrix[r][c] = bit(14 - idx)

    # Bottom-left & top-right
    for idx in range(7):
        matrix[size - 1 - idx][8] = bit(14 - idx)
    for idx in range(8):
        matrix[8][size - 8 + idx] = bit(7 - idx)


def _penalty_score(matrix: list[list[int]]) -> int:
    size = len(matrix)
    penalty = 0

    # Rule 1: 5+ consecutive same-color modules in row or column
    for r in range(size):
        run_color = matrix[r][0]
        run_len = 1
        for c in range(1, size):
            if matrix[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    for c in range(size):
        run_color = matrix[0][c]
        run_len = 1
        for r in range(1, size):
            if matrix[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = matrix[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    # Rule 2: 2x2 blocks of same color
    for r in range(size - 1):
        for c in range(size - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                penalty += 3

    # Rule 3: finder-like patterns 1011101 with 4 light modules before or after
    pattern_a = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pattern_b = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = matrix[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pattern_a or seg == pattern_b:
                penalty += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(matrix[r + k][c] for k in range(11))
            if seg == pattern_a or seg == pattern_b:
                penalty += 40

    # Rule 4: dark module ratio
    dark = sum(sum(row) for row in matrix)
    total = size * size
    percent = (dark * 100) // total
    prev_mult = (percent // 5) * 5
    next_mult = prev_mult + 5
    penalty += min(abs(prev_mult - 50) // 5, abs(next_mult - 50) // 5) * 10
    return penalty


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode a UTF-8 string into a 2D QR bit matrix (1 = dark, 0 = light)."""
    payload = text.encode("utf-8")
    version = _select_version(len(payload))
    codewords = _encode_data_codewords(payload, version)
    bits = _build_interleaved_bits(codewords, version)

    base_matrix, reserved = _init_matrix(version)
    _place_data_bits(base_matrix, reserved, bits)

    size = len(base_matrix)
    best_matrix: list[list[int]] | None = None
    best_penalty = 10**9

    for mask_id in range(8):
        cand: list[list[int]] = [
            [
                (base_matrix[r][c] or 0)
                if reserved[r][c]
                else ((base_matrix[r][c] or 0) ^ (1 if _mask_condition(mask_id, r, c) else 0))
                for c in range(size)
            ]
            for r in range(size)
        ]
        _apply_format_info(cand, mask_id)
        score = _penalty_score(cand)
        if score < best_penalty:
            best_penalty = score
            best_matrix = cand

    assert best_matrix is not None
    return best_matrix


def generate_qr_svg(text: str, module_px: int = 8, quiet_modules: int = 4) -> str:
    """Return a standalone SVG QR code string for the given text."""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    total_modules = size + quiet_modules * 2
    img_px = total_modules * module_px

    rects: list[str] = []
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                x = (c + quiet_modules) * module_px
                y = (r + quiet_modules) * module_px
                rects.append(f'<rect x="{x}" y="{y}" width="{module_px}" height="{module_px}"/>')

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {img_px} {img_px}" '
        f'width="{img_px}" height="{img_px}" shape-rendering="crispEdges">'
        f'<rect width="{img_px}" height="{img_px}" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g>'
        f'</svg>'
    )
