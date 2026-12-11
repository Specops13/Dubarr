"""QR code generator for two-factor setup: byte mode, error correction M, versions 1-10.

Copied from UpdateWatch v3, where it was checked against a real decoder at
every size. Standard library only.
"""

from __future__ import annotations


def _gf() -> tuple[list[int], list[int]]:
    exp, lg, v = [0] * 512, [0] * 256, 1
    for i in range(255):
        exp[i] = v
        lg[v] = i
        v <<= 1
        if v & 0x100:
            v ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, lg


GEXP, GLOG = _gf()


def _gmul(a: int, b: int) -> int:
    return 0 if not a or not b else GEXP[GLOG[a] + GLOG[b]]


def _rs(data: list[int], n: int) -> list[int]:
    """Reed-Solomon error correction codewords."""
    gen = [1]
    for i in range(n):
        ng = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            ng[j] ^= g
            ng[j + 1] ^= _gmul(g, GEXP[i])
        gen = ng
    rem = list(data) + [0] * n
    for i in range(len(data)):
        f = rem[i]
        if f:
            for j, g in enumerate(gen):
                rem[i + j] ^= _gmul(g, f)
    return rem[len(data):]


# version -> (EC codewords per block, [(block count, data codewords per block)])
QR_M = {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
        5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]),
        8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)])}
QR_ALIGN = {2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
            8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
QR_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _penalty(a: list[list[int]], n: int) -> int:
    p = 0
    for grid in (a, [list(col) for col in zip(*a)]):
        for row in grid:
            run, prev = 0, None
            for v in row:
                if v == prev:
                    run += 1
                else:
                    if run >= 5:
                        p += run - 2
                    run, prev = 1, v
            if run >= 5:
                p += run - 2
            s = "".join(map(str, row))
            p += 40 * (s.count("10111010000") + s.count("00001011101"))
    for r in range(n - 1):
        for c in range(n - 1):
            if a[r][c] == a[r][c + 1] == a[r + 1][c] == a[r + 1][c + 1]:
                p += 3
    return p + abs(sum(map(sum, a)) * 20 - n * n * 10) // (n * n) * 10


def qr_matrix(text: str) -> list[list[int]]:
    """Return the QR module grid (1 = dark) for ``text``."""
    data = text.encode()
    for ver in range(1, 11):
        ec, blocks = QR_M[ver]
        cap = sum(nb * d for nb, d in blocks)
        cc = 8 if ver < 10 else 16
        if 4 + cc + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("too long for a QR code")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(cc - 1, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0
    while len(cw) < cap:
        cw.append((0xEC, 0x11)[pad])
        pad ^= 1
    dblocks, k = [], 0
    for nb, d in blocks:
        for _ in range(nb):
            dblocks.append(cw[k:k + d])
            k += d
    eblocks = [_rs(b, ec) for b in dblocks]
    final = ([b[i] for i in range(max(map(len, dblocks))) for b in dblocks if i < len(b)]
             + [b[i] for i in range(ec) for b in eblocks])
    stream = [(c >> i) & 1 for c in final for i in range(7, -1, -1)]
    n = 17 + 4 * ver
    m: list[list[int | None]] = [[None] * n for _ in range(n)]
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= r0 + r < n and 0 <= c0 + c < n:
                    m[r0 + r][c0 + c] = int(0 <= r <= 6 and 0 <= c <= 6 and (
                        r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)))
    for i in range(8, n - 8):
        m[6][i] = m[i][6] = int(i % 2 == 0)
    al = QR_ALIGN.get(ver, [])
    for r in al:
        for c in al:
            if (r, c) in ((al[0], al[0]), (al[0], al[-1]), (al[-1], al[0])):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    m[r + dr][c + dc] = int(max(abs(dr), abs(dc)) != 1)
    m[n - 8][8] = 1
    for i in range(9):
        for r, c in ((8, i), (i, 8)):
            if m[r][c] is None:
                m[r][c] = 0
    for i in range(8):
        for r, c in ((8, n - 1 - i), (n - 1 - i, 8)):
            if m[r][c] is None:
                m[r][c] = 0
    if ver >= 7:
        rem = ver << 12
        for i in range(17, 11, -1):
            if rem >> i & 1:
                rem ^= 0x1F25 << (i - 12)
        vi = (ver << 12) | rem
        for i in range(18):
            a, b = n - 11 + i % 3, i // 3
            m[a][b] = m[b][a] = vi >> i & 1
    fixed = [[v is not None for v in row] for row in m]
    i, c, up = 0, n - 1, True
    while c > 0:
        if c == 6:
            c -= 1
        for kk in range(n):
            r = n - 1 - kk if up else kk
            for cc_ in (c, c - 1):
                if not fixed[r][cc_]:
                    m[r][cc_] = stream[i] if i < len(stream) else 0
                    i += 1
        c -= 2
        up = not up
    best: tuple[int, list[list[int]]] | None = None
    for mask in range(8):
        a = [list(row) for row in m]
        for r in range(n):
            for c in range(n):
                if not fixed[r][c] and QR_MASKS[mask](r, c):
                    a[r][c] ^= 1
        rem = mask << 10
        for j in range(14, 9, -1):
            if rem >> j & 1:
                rem ^= 0x537 << (j - 10)
        f = ((mask << 10) | rem) ^ 0x5412

        def bit(j: int, f: int = f) -> int:
            return f >> j & 1

        for j in range(6):
            a[j][8] = bit(j)
        a[7][8], a[8][8], a[8][7] = bit(6), bit(7), bit(8)
        for j in range(9, 15):
            a[8][14 - j] = bit(j)
        for j in range(8):
            a[8][n - 1 - j] = bit(j)
        for j in range(8, 15):
            a[n - 15 + j][8] = bit(j)
        a[n - 8][8] = 1
        pen = _penalty(a, n)
        if best is None or pen < best[0]:
            best = (pen, a)
    assert best is not None
    return best[1]


def qr_svg(text: str) -> str:
    """Return ``text`` as a QR code SVG with a 4-module quiet zone."""
    a = qr_matrix(text)
    n, b = len(a), 4
    path = "".join(f"M{c + b},{r + b}h1v1h-1z" for r in range(n) for c in range(n) if a[r][c])
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n + 2 * b} {n + 2 * b}" '
            f'shape-rendering="crispEdges"><rect width="100%" height="100%" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')
