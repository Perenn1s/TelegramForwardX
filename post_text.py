"""Fit Telegram text into X posts: count as X does, split long text into a thread.

X weighs characters (twitter-text v3): most Latin/Cyrillic/punctuation count 1,
everything else (CJK, emoji, ...) counts 2, every link counts 23, and an
account without Premium may post 280. Live, a 645-character Chinese message
(1,289 by X's count) left Post disabled forever and blocked the queue.

The count here never comes out lower than X's, so a part never exceeds the
limit; it can come out a little higher (e.g. for some emoji sequences), which
only means an occasional part ends a few characters early.
"""

import re
import unicodedata

MAX_WEIGHT = 280
URL_WEIGHT = 23
# Code points X counts as 1; all others count 2.
LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
# X counts an emoji with its variation selector as one emoji (2), so the
# selector adds only what the emoji itself lacks. After anything else, and
# for skin tones, X may count it on its own: it keeps its full weight.
VARIATION_SELECTORS = (0xFE0E, 0xFE0F)
EMOJI_BASES = ((0x00A9, 0x00A9), (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122),
               (0x2139, 0x2139), (0x2190, 0x21FF), (0x2300, 0x23FF), (0x24C2, 0x24C2), (0x25A0, 0x27BF),
               (0x2900, 0x297F), (0x2B00, 0x2BFF), (0x3030, 0x3030), (0x303D, 0x303D), (0x3297, 0x3299),
               (0x1F000, 0x1FAFF))
SKIN_TONES = (0x1F3FB, 0x1F3FF)
ZERO_WIDTH_JOINER = 0x200D
URL_CHARS = r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]"
# A link with a scheme counts 23. Punctuation that X leaves outside a link
# is counted on its own.
SCHEME_URL = re.compile(rf"https?://(?:[A-Za-z0-9-]+\.)+[A-Za-z]{{2,}}(?::\d+)?(?:/{URL_CHARS}*)?", re.IGNORECASE)
# X may also link a bare domain; counted as at least 23, whether or not it does.
BARE_DOMAIN = re.compile(rf"(?<![A-Za-z0-9@#$_.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{{2,}}(?:/{URL_CHARS}*)?")
URL_TRAILING = ".,;:!?'\")]"
# Preferred places to end a part, best first. Each is a regex matched against
# the text just before the cut.
BREAKS = (
    re.compile(r"\n[ \t\u3000]*\n[ \t\u3000]*\Z"),                    # blank line
    re.compile(r"\n[ \t\u3000]*\Z"),                                    # line end
    re.compile(r"[。！？!?…；;](?:[”’」』）)】\"']*)[ \t\u3000]*\Z"),  # sentence end
    re.compile(r"\.[”’\"')]*[ \t]+\Z"),                               # Latin sentence end
    re.compile(r"[，,、：:][ \t\u3000]*\Z|[ \t\u3000]+\Z"),               # clause end or space
)
# A part is not ended at a preferred place earlier than this share of the limit.
MIN_FILL = 0.5
# Removed where text is cut between parts, so no part starts or ends blank.
CUT_WHITESPACE = " \t\r\n\u3000"


def char_weight(code_point):
    return 1 if in_ranges(code_point, LIGHT_RANGES) else 2


def units(text):
    """(start, end, weight) pieces that are never cut apart, in order."""
    links = []
    for pattern, minimum in ((SCHEME_URL, False), (BARE_DOMAIN, True)):
        for match in pattern.finditer(text):
            start, end = match.span()
            while end > start and text[end - 1] in URL_TRAILING:
                end -= 1
            if any(start < other_end and other_start < end for other_start, other_end, _ in links):
                continue
            plain = sum(char_weight(ord(char)) for char in text[start:end])
            links.append((start, end, max(URL_WEIGHT, plain) if minimum else URL_WEIGHT))
    links.sort()
    pieces, position = [], 0
    for start, end, weight in links + [(len(text), len(text), 0)]:
        for index in range(position, start):
            add_char(pieces, text, index)
        if end > start:
            pieces.append((start, end, weight))
        position = max(position, end)
    return pieces


def in_ranges(code_point, ranges):
    return any(low <= code_point <= high for low, high in ranges)


def add_char(pieces, text, index):
    """Append text[index], joined to the piece before it when cutting between
    them would break one visible character (emoji sequence, accent)."""
    char = text[index]
    code_point, weight = ord(char), char_weight(ord(char))
    before = ord(text[index - 1]) if pieces and pieces[-1][1] == index else None
    join = before is not None and (
        before == ZERO_WIDTH_JOINER or code_point == ZERO_WIDTH_JOINER
        or unicodedata.combining(char) or unicodedata.category(char) == "Me"
        or (code_point in VARIATION_SELECTORS or in_ranges(code_point, (SKIN_TONES,))) and before >= 0x2000
        or code_point in VARIATION_SELECTORS and in_ranges(before, EMOJI_BASES))
    if join and code_point in VARIATION_SELECTORS and in_ranges(before, EMOJI_BASES):
        weight = max(0, 2 - char_weight(before))
    if join:
        begin, _, total = pieces[-1]
        pieces[-1] = (begin, index + 1, total + weight)
    else:
        pieces.append((index, index + 1, weight))


def weighted_length(text):
    """X's character count for text, never lower than X's own."""
    return sum(weight for _, _, weight in units(unicodedata.normalize("NFC", text)))


def fits(text, limit=MAX_WEIGHT):
    return weighted_length(text) <= limit


def split_post(text, limit=MAX_WEIGHT):
    """Split text into parts of at most `limit`, at the best nearby break.

    Text that already fits is returned unchanged as the only part. Otherwise
    the parts are NFC-normalized, contain every non-blank character in order,
    and are trimmed only where they were cut.
    """
    if fits(text, limit):
        return [text]
    text = unicodedata.normalize("NFC", text).strip(CUT_WHITESPACE)
    pieces = units(text)
    parts, first = [], 0
    while first < len(pieces):
        total, last = 0, first
        while last < len(pieces) and total + pieces[last][2] <= limit:
            total += pieces[last][2]
            last += 1
        if last == len(pieces):
            cut = len(pieces)
        else:
            cut = best_cut(text, pieces, first, last, limit) if last > first else first + 1
        part = text[pieces[first][0]:pieces[cut - 1][1]].strip(CUT_WHITESPACE)
        if part:
            parts.append(part)
        first = cut
        # Drop the whitespace the cut was made at.
        while first < len(pieces) and text[pieces[first][0]:pieces[first][1]] in CUT_WHITESPACE:
            first += 1
    return parts


def best_cut(text, pieces, first, last, limit):
    """Index of the first piece of the next part: the best break in [first, last)."""
    floor = limit * MIN_FILL
    start = pieces[first][0]
    for pattern in BREAKS:
        weight = sum(piece[2] for piece in pieces[first:last])
        for cut in range(last, first, -1):
            if weight < floor:
                break
            if pattern.search(text, start, pieces[cut - 1][1]):
                return cut
            weight -= pieces[cut - 1][2]
    return last
