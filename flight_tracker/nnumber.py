"""Convert a US tail number (N-number) to its 24-bit ICAO hex address.

Some flights never broadcast a callsign and show up only as their airframe
(for example N320NB = a36f7e). Knowing the tail number lets us match the
aircraft by hex instead.
"""
from typing import Optional

CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no I or O
DIGITS = "0123456789"
ICAO_OFFSET = 0xA00001

SUFFIX_SIZE = 1 + len(CHARSET) * (1 + len(CHARSET))           # 601
BUCKET4_SIZE = 1 + len(CHARSET) + len(DIGITS)                # 35
BUCKET3_SIZE = len(DIGITS) * BUCKET4_SIZE + SUFFIX_SIZE      # 951
BUCKET2_SIZE = len(DIGITS) * BUCKET3_SIZE + SUFFIX_SIZE      # 10111
BUCKET1_SIZE = len(DIGITS) * BUCKET2_SIZE + SUFFIX_SIZE      # 101711


def _suffix_offset(s: str) -> int:
    if not s:
        return 0
    count = (len(CHARSET) + 1) * CHARSET.index(s[0]) + 1
    if len(s) == 2:
        count += CHARSET.index(s[1]) + 1
    return count


def _valid(n: str) -> bool:
    if not 1 <= len(n) <= 5 or n[0] not in "123456789":
        return False
    letters = False
    for i, ch in enumerate(n):
        if ch in CHARSET:
            letters = True
            if i == 0:
                return False
        elif ch in DIGITS:
            if letters:
                return False  # digits can't follow letters
        else:
            return False
    # at most 2 trailing letters, and only 1 if there are already 4 digits
    trailing = len(n) - len(n.rstrip(CHARSET))
    digits = len(n) - trailing
    return trailing <= 2 and not (digits == 4 and trailing > 1)


def n_to_icao(tail: str) -> Optional[str]:
    """Return lowercase hex like 'a36f7e' for 'N320NB', or None if not a valid US N-number."""
    n = tail.strip().upper().replace("-", "")
    if n.startswith("N"):
        n = n[1:]
    if not _valid(n):
        return None

    out = ICAO_OFFSET + (int(n[0]) - 1) * BUCKET1_SIZE
    sizes = [BUCKET2_SIZE, BUCKET3_SIZE, BUCKET4_SIZE]
    for pos in range(1, len(n)):
        ch = n[pos]
        if pos == 4:  # last position: one letter or one digit
            out += 1 + (CHARSET.index(ch) if ch in CHARSET else len(CHARSET) + int(ch))
            break
        if ch in CHARSET:
            out += _suffix_offset(n[pos:])
            break
        out += SUFFIX_SIZE + int(ch) * sizes[pos - 1]
    return f"{out:06x}"
