"""
Phase A - harvest the tick boxes from the BLANK template PDF.

The template is a true vector PDF with a live text layer, so it tells us - exactly and
for free - where every tick box is, which question it belongs to, what its option is
called, and whether the question is pick-one or pick-many. Nothing has to be guessed
from a scan, and nothing has to be read by a model.

Why a white rectangle is a box: in this template every place a human writes or ticks is
drawn as a white-filled rect, fill == (1,1,1). Printed chrome (rules, shading, the Urdu
glyph outlines that masquerade as tiny boxes) is drawn in other colours, so one colour
test separates the two. A tick box is then simply a lone white rect narrower than
CHECKBOX_MAX_W - wider ones are entry boxes and evenly-pitched runs are character grids,
both of which are recognised here only so they can be discarded.

Output: build/checkbox_schema.json
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, asdict

import fitz

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLANK = os.path.join(ROOT, "Forms", "Account_Opening_Form_blank template.pdf")
OUT = os.path.join(ROOT, "build", "checkbox_schema.json")

# ---------------------------------------------------------------- tuning knobs
WHITE_TOL = 0.02         # how close fill must be to pure white
MIN_W, MIN_H = 4.0, 6.0  # ignore vector dust
MAX_H = 45.0             # tallest input area (signature / stamp blocks reach ~35)
BLOCK_MIN_H = 20.0       # at/above this a box is a signature-or-stamp sized block
CELL_MAX_W = 21.0        # widest char-grid cell (Reference Name cells are 19.5)
CHECKBOX_MAX_W = 14.0    # a lone box this narrow is a tick box, not an entry box
ROW_TOL = 3.0            # y0 within this => same visual row
DEDUPE_TOL = 1.5         # near-identical rects are the same box

# Teal used for section headings, RGB approx (0.0, 0.662, 0.591)
TEAL = (0.0, 0.662, 0.591)


def is_white(fill) -> bool:
    if fill is None:
        return False
    try:
        return all(abs(c - 1.0) <= WHITE_TOL for c in fill[:3])
    except TypeError:
        return False


def is_teal(color) -> bool:
    if color is None:
        return False
    try:
        return all(abs(c - t) < 0.12 for c, t in zip(color[:3], TEAL))
    except TypeError:
        return False


# ------------------------------------------------------------------ data model
@dataclass
class Box:
    """One physical white rectangle on the page."""
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def w(self) -> float:
        return self.x1 - self.x0

    @property
    def h(self) -> float:
        return self.y1 - self.y0

    def as_list(self):
        return [round(self.x0, 2), round(self.y0, 2), round(self.x1, 2), round(self.y1, 2)]


@dataclass
class Checkbox:
    id: str
    page: int
    label: str                   # the option printed beside the box ("Male", "Yes")
    rect: list                   # box geometry in PDF points
    section: str = ""            # the form's own heading above it
    group: str = ""              # the question this option belongs to
    select_mode: str = ""        # "one" | "many", taken from the form's own wording
    mirror: bool = False         # a right-hand Urdu-column duplicate of another box
    row_y: float = 0.0
    kind: str = "checkbox"       # constant; kept so consumers can assert on it


# ------------------------------------------------------------- vector harvest
def harvest_white_rects(page) -> list[Box]:
    out: list[Box] = []
    for item in page.get_drawings():
        if not is_white(item.get("fill")):
            continue
        r = item["rect"]
        if r.width < MIN_W or r.height < MIN_H or r.height > MAX_H:
            continue
        out.append(Box(r.x0, r.y0, r.x1, r.y1))

    # drop near-duplicates (fill + stroke drawn as two paths)
    out.sort(key=lambda b: (round(b.y0, 1), b.x0))
    kept: list[Box] = []
    for b in out:
        dup = False
        for k in kept:
            if (abs(b.x0 - k.x0) < DEDUPE_TOL and abs(b.y0 - k.y0) < DEDUPE_TOL
                    and abs(b.x1 - k.x1) < DEDUPE_TOL and abs(b.y1 - k.y1) < DEDUPE_TOL):
                dup = True
                break
        if not dup:
            kept.append(b)
    return kept


def group_rows(boxes: list[Box]) -> list[list[Box]]:
    rows: list[list[Box]] = []
    for b in sorted(boxes, key=lambda b: (b.y0, b.x0)):
        for row in rows:
            if abs(row[0].y0 - b.y0) <= ROW_TOL:
                row.append(b)
                break
        else:
            rows.append([b])
    for row in rows:
        row.sort(key=lambda b: b.x0)
    return rows


def split_runs(row: list[Box]) -> list[list[Box]]:
    """Split a row into evenly-pitched runs of same-width narrow cells (char grids)
    versus standalone boxes.

    This matters even though grids are thrown away: a date grid's cells are ~11pt wide,
    which is inside CHECKBOX_MAX_W, so without the run test every "D D M M Y Y Y Y" cell
    on the form would be harvested as its own tick box.
    """
    runs: list[list[Box]] = []
    cur: list[Box] = [row[0]]
    for prev, b in zip(row, row[1:]):
        gap = b.x0 - prev.x1
        same_w = abs(b.w - prev.w) < 1.5
        narrow = b.w <= CELL_MAX_W and prev.w <= CELL_MAX_W
        contiguous = -1.0 <= gap <= 3.0          # cells touch or nearly touch
        if same_w and narrow and contiguous:
            cur.append(b)
        else:
            runs.append(cur)
            cur = [b]
    runs.append(cur)
    return runs


# --------------------------------------------------------------- text harvest
CHAR_GAP_MIN = 0.7      # pt. Measured: a printed space here shows as a 1.0-1.1pt gap
                        # between glyphs, while letters inside a word sit ~0pt apart.


def page_words(page):
    """(x0,y0,x1,y1,text) for every word, PDF points.

    Built from character positions rather than PyMuPDF's own word split, because this
    template's text layer drops some spaces: "What is the purpose of this form?" arrives
    as the tokens "isthe" and "thisform", and page 2 has "EmploymentStatus". The space is
    still on the page - it is a ~1pt gap between glyphs - so a word is cut at a wide gap
    as well as at a real space character. Without this the gap is invisible to every
    consumer and the option name reaches the UI with the words run together.
    """
    out = []
    for blk in page.get_text("rawdict")["blocks"]:
        for line in blk.get("lines", []):
            # One character stream per line, not per span. A word is routinely split across
            # spans by styling - "Female" arrives as "F" then "emale" - and flushing at a
            # span boundary turns that into two words, so the option reads "F emale".
            chars = [(ch, sp.get("size", 10.0))
                     for sp in line.get("spans", []) for ch in sp.get("chars", [])]
            cur, box, prev_right = "", None, None
            for ch, size in chars:
                c = ch["c"]
                bx0, by0, bx1, by1 = ch["bbox"]
                gap_min = max(CHAR_GAP_MIN, 0.06 * size)
                if c.isspace() or (cur and prev_right is not None
                                   and bx0 - prev_right > gap_min):
                    if cur.strip():
                        out.append((*box, cur))
                    cur, box = "", None
                prev_right = bx1
                if c.isspace():
                    continue
                cur += c
                box = (bx0, by0, bx1, by1) if box is None else (
                    box[0], min(box[1], by0), max(box[2], bx1), max(box[3], by1))
            if cur.strip():
                out.append((*box, cur))
    return out


HEAD_MARGIN_X = 40.0      # a section heading starts at the page margin (measured 27-35)


def is_band(color) -> bool:
    """The pale teal strip the form prints behind every section heading.

    Note it can never match a white input rect: r is capped below 0.95.
    """
    if color is None:
        return False
    try:
        r, g, b = color[:3]
    except (TypeError, ValueError):
        return False
    return (0.6 < r < 0.95 and g > r + 0.03 and b > r + 0.02 and abs(g - b) < 0.06)


def band_rects(page) -> list:
    """The heading strips on this page.

    A strip runs the width of the form. The width test is what keeps the same pale fill
    used for cell shading from being read as a heading: without it the "P K" printed
    inside the IBAN cells becomes a section and takes over "For Bank Use Only".
    """
    wide = page.rect.width * 0.5
    return [dr["rect"] for dr in page.get_drawings()
            if is_band(dr.get("fill")) and dr["rect"].width >= wide]


def page_sections(page) -> list[tuple[float, str]]:
    """(y, heading) for section headings, top to bottom.

    A heading is text sitting on the form's pale teal strip. That is the form's own
    grammar - the same reasoning that makes a white rect an input - and it is the only
    test that separates a heading from the document title, which is styled identically
    (12.2pt, bold) but has no strip behind it.

    Styling alone does not work. Requiring teal *and* bold leaves whole blocks
    unsectioned: "Residential Address", "Work Address" and "Permanent Address" are bold
    but grey, while "Financial Supporter Details for Housewives" is teal but not bold.
    Relaxing to a size threshold instead loses "For Bank Use Only" at 10pt and promotes
    the two title lines into sections.
    """
    bands = band_rects(page)
    heads = []
    for blk in page.get_text("dict")["blocks"]:
        for line in blk.get("lines", []):
            txt, size, teal, bold = "", 0.0, False, False
            for sp in line["spans"]:
                txt += sp["text"]
                size = max(size, sp["size"])
                if "bold" in sp.get("font", "").lower():
                    bold = True
                # PyMuPDF gives span colour as packed sRGB int
                c = sp.get("color", 0)
                rgb = ((c >> 16) & 255) / 255, ((c >> 8) & 255) / 255, (c & 255) / 255
                if is_teal(rgb):
                    teal = True
            txt = clean_label(txt.strip())
            if size < 9.5 or len(txt) <= 2 or txt.startswith("Page"):
                continue
            bb = fitz.Rect(line["bbox"])

            # Two kinds of heading, because the form draws them two ways. Teal and bold is
            # the original test and still the only thing that finds page 4's, which carry
            # no strip at all and one of which ("UNDERTAKING") is centred at x0 260.
            styled = teal and bold

            # The rest sit on the pale strip: page 2's "Work Address" and "Permanent
            # Address" are bold but grey, and its "Financial Supporter Details for
            # Housewives" is teal but not bold. Requiring the page margin is what stops
            # the placeholder glyphs printed inside input grids - the IBAN's "P K" and
            # "H A B B 0", indented to x0 72-320 - from becoming sections and displacing
            # the real ones. Every genuine heading starts at x0 27-41.
            banded = bb.x0 <= HEAD_MARGIN_X and any(
                r.intersects(bb) and r.get_area() > bb.get_area() * 0.8 for r in bands)

            if styled or banded:
                heads.append((bb.y0, txt))
    heads.sort()
    return heads


def section_for(y: float, heads: list[tuple[float, str]]) -> str:
    cur = ""
    for hy, name in heads:
        if hy <= y + 2:
            cur = name
        else:
            break
    return cur


# ----------------------------------------------------------- label assignment
STOP = {"", "-", "/", ":", "|"}

# This template sets text with typographic ligatures and curly quotes, so the text
# layer yields "Veriﬁed" (U+FB01) and "Father’s". Left alone they leak into option names
# and break plain-ASCII consumers such as the Windows console and most CSV readers.
TYPOGRAPHY = str.maketrans({
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    "ﬅ": "st", "ﬆ": "st", "‘": "'", "’": "'",
    "“": '"', "”": '"', "–": "-", "—": "-", " ": " ",
})


def clean_label(s: str) -> str:
    s = s.translate(TYPOGRAPHY)
    # The template's text layer loses the space inside some labels, arriving as one token:
    # "EmploymentStatus", "PrivateService", "FinancialSupporter". Splitting on a
    # lowercase-then-uppercase boundary restores it and cannot touch an acronym, which has
    # no such boundary - CNIC, IBAN, NTN, DFI and PKR all come through untouched.
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*\((?:Please select[^)]*|Select one|Select all that apply|if applicable|If applicable)\)\s*",
               " ", s, flags=re.I)
    # An unclosed bracket means the probe clipped a printed instruction that runs onto
    # another line - "Nature of Business (Please select and" is really "(Please select and
    # provide details)". The instruction is not part of the question either way, and the
    # probe cannot reach the closing line without swallowing neighbouring rows.
    if s.count("(") > s.count(")"):
        s = s[:s.rindex("(")].strip()
    # Urdu is drawn as vector outlines, so a bilingual label often leaves the
    # English acronym stranded twice: "CIF Opening Date CIF" -> "CIF Opening Date"
    toks = s.split()
    if len(toks) > 1 and toks[-1] in toks[:-1]:
        toks = toks[:-1]
    return " ".join(toks).strip(" :,-")


LEFT_LIMIT = 300.0
# How far left the FIRST tick box of a row may look for its question. A row that opens
# with a tick box has nothing else on it to confuse the probe - whatever is printed to
# its left is the question - and the questions are long: "Is the customer a Politically
# Exposed Person (PEP) or a Family Member/Close Relative/Associate of a PEP?" runs 415pt
# before its Yes box, and LEFT_LIMIT alone truncated it to "Person (PEP) or a Family
# Member/Close Relative/Associate of a PEP?". Later boxes on the row keep the tighter
# limit, because for them the text further left belongs to the options already claimed.
FIRST_LEFT_LIMIT = 460.0
RIGHT_LIMIT = 190.0
# Gap that ends a tick box's option label. Measured over every option on this form: the
# widest gap *inside* a real label is 1.95pt ("Parent Ownership", "Armed Forces"), and
# nothing at all falls between 2 and 6pt. The one gap above that is 6.89pt, on page 9,
# where "No" is followed by the next question - "Basic Applicant's Salary is Credited in
# HBL A/c:" - which the old 11pt rule swallowed into the option, hiding a whole question.
# 4pt sits in the empty band between the two populations, twice the widest real gap.
MAX_GAP = 4.0
# The left probe needs a far looser gap: Urdu on this form is drawn as vector
# outlines, not text, so a bilingual question like "Gender <urdu>" leaves a wide
# hole in the text layer that a tight rule would cut at.
MAX_GAP_LEFT = 45.0
LINE_TOL = 4.0       # y-centre spread within one printed line
# A question printed above its options sits within one row gap of them.
ABOVE_MAX_DY = 17.0
ABOVE_REACH = 320.0


def lines_in(words, x0, y0, x1, y1) -> list[list[tuple[float, float, str]]]:
    """Words whose centre falls in the window, grouped into printed lines and
    returned top-to-bottom, each line ordered left-to-right.

    Reading order matters: questions here routinely wrap over two or three lines
    ("Do you have any other relationship with the Bank / DFI?"), and sorting by x
    alone shuffles them into nonsense.
    """
    buckets: list[tuple[float, list]] = []
    for wx0, wy0, wx1, wy1, t in words:
        cx, cy = (wx0 + wx1) / 2, (wy0 + wy1) / 2
        if not (x0 <= cx <= x1 and y0 <= cy <= y1) or t in STOP:
            continue
        for cy0, bucket in buckets:
            if abs(cy0 - cy) <= LINE_TOL:
                bucket.append((wx0, wx1, t))
                break
        else:
            buckets.append((cy, [(wx0, wx1, t)]))
    buckets.sort(key=lambda z: z[0])
    for _, bucket in buckets:
        bucket.sort()
    return [b for _, b in buckets]


def probe_right(words, b: Box, stop_x: float):
    """Option label printed to the right of a tick box.

    Bounded three ways: by the next box on the row, by RIGHT_LIMIT, and - the one
    that actually matters - by the first wide gap. Without the gap rule the last
    checkbox of a row swallows the following field's label, turning "No" into
    "No HBL Customer Since".
    """
    # Cap the vertical reach. Signature and stamp blocks are ~31pt tall, and a pad
    # proportional to that spans whole neighbouring rows - which is how "Approved By"
    # became "Yes Approved By Date Received D D M M Y Y Y Y P.A. No.".
    pad = min(b.h * 0.55, 7.0)
    hi = min(b.x1 + RIGHT_LIMIT, stop_x)
    out, end, anchor = [], b.x1, None
    for line in lines_in(words, b.x1 + 0.5, b.y0 - pad, hi, b.y1 + pad):
        # a continuation line must start roughly under the first line's start
        start = b.x1 + 8.0 if anchor is None else anchor + 15.0
        taken, prev = [], None
        for wx0, wx1, t in line:
            if prev is None:
                if wx0 > start:
                    break
            elif wx0 - prev > MAX_GAP:
                break
            taken.append(t)
            prev = wx1
            end = max(end, wx1)
        if not taken:
            continue
        if anchor is None:
            anchor = line[0][0]
        out.append(" ".join(taken))
    return clean_label(" ".join(out)), end


def probe_left(words, b: Box, start_x: float, limit: float = LEFT_LIMIT,
               headings: frozenset = frozenset()) -> tuple[str, str]:
    """The question printed to the left of a tick box. Same gap rule, walked
    right-to-left away from the box.

    Returns (cleaned, raw). The raw form is kept because the parentheticals that
    clean_label strips - "(Select one)", "(Select all that apply)" - are exactly
    what tells us whether the group is radio or multi-select.

    A section heading caught in the window is dropped, but only when the row has a label
    of its own to fall back on. Page 3's "Car Loan Category" row sits close enough under
    its own "Car Loan" heading for both lines to land in the probe window, which named
    the question "Car Loan Car Loan Category".

    It cannot be dropped unconditionally, because on this form a heading is sometimes the
    only question there is: the "Credit Card" row prints its five card options with
    nothing to their left but that heading, and dropping it handed all five to the
    previous question. Same for a row whose own text is a bare parenthetical - page 3's
    "(Mobile Banking, Internet Banking and Direct Transfer)..." is an explanation of the
    heading above it, not a question that can stand alone - which is exactly what an
    opening bracket says.
    """
    pad = min(b.h * 0.55, 7.0)
    lo = max(b.x0 - limit, start_x)
    out: list[tuple[str, bool]] = []
    for line in lines_in(words, lo, b.y0 - pad, b.x0 - 1.0, b.y1 + pad):
        taken, prev = [], None
        for wx0, wx1, t in reversed(line):
            if prev is not None and prev - wx1 > MAX_GAP_LEFT:
                break
            taken.append(t)
            prev = wx0
        if taken:
            text = " ".join(reversed(taken))
            out.append((text, clean_label(text) in headings))

    body = " ".join(t for t, is_head in out if not is_head)
    raw = body if body and not clean_label(body).startswith("(") \
        else " ".join(t for t, _ in out)
    return clean_label(raw), raw


def probe_above(words, b: Box) -> str:
    """The question printed on the line above a tick box.

    Used only for a row that opens with a tick box at the page margin, because that is
    the one shape where a question cannot be to the left: page 3 prints "What would you
    like to apply for? (Please select)" and then puts Credit Card / Personal Loan /
    Ready Cash / Car Loan on the next line, starting at the margin. With nothing to the
    left, those four options were inherited by the question above them - the HBL Digital
    Banking Yes/No - which both hid a real question and gave that one six options.

    Deliberately not tried for every box: the line above an arbitrary tick box is usually
    the previous row's own fields ("Designation", "Nearest Landmark", "Branch Code"), so
    a general above-probe invents questions that are not on the form.
    """
    lines = lines_in(words, b.x0 - 4.0, b.y0 - ABOVE_MAX_DY,
                     b.x0 + ABOVE_REACH, b.y0 - 1.0)
    if not lines:
        return ""
    return clean_label(" ".join(t for _, _, t in lines[-1]))


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _same_question(q: str, carry: dict) -> bool:
    """Is the text left of this tick box really the question we are already inside?

    Two ways the left probe is fooled, both of which invent a question that is not on the
    form and split one real question in half:

    A wrapped question label is read again on its second line - page 2 prints
    "Employment/" and then "Business Type" beneath it at the same margin - so the probe
    sees only the tail. That split one 9-option pick-one into two, and two halves each
    elect their own winner, which turned a double tick into two valid answers instead of
    one over-ticked question.

    An option that sits a few points lower than its siblings starts a new row, so the probe
    sweeps left across the options already claimed and reports their printed words as a
    question: "Other (Please specify)" became a question called "Import/Export
    Manufacturing Agriculture Trading" - the four options next to it. If the text is just
    those options' own words, it is not a question.
    """
    cur = carry.get("group", "")
    if not cur or q == cur:
        return bool(cur) and q == cur
    nq = _squash(q)
    if nq and _squash(cur).endswith(nq):
        return True                                   # second line of the same label
    # The probe swept across options already claimed, so the text is exactly those option
    # words run together. Equality, not containment: page 5's list marker "c." squashes to
    # "c", which is a substring of "detailsoffeesandcharges" - the letter inside "charges" -
    # and a containment test merged item c. into item b. on that alone.
    opts = carry.get("opts", [])
    runs = {_squash("".join(opts[i:])) for i in range(len(opts))}
    return bool(nq) and nq in (runs - {""})           # the options' own words


def select_mode_of(raw: str) -> str:
    low = raw.lower()
    if "all that apply" in low:
        return "many"
    if "select one" in low or "please select" in low:
        return "one"
    return ""


def build_page(page, pno: int, carry: dict) -> list[Checkbox]:
    """carry: mutable dict holding the last checkbox group seen, so that groups can
    span rows (Education, Property Status, Source of Income ...).

    Non-checkbox boxes are still classified, even though none of them is emitted: an
    entry box ends whatever question was running, and it moves the frontier that decides
    which printed text is still unclaimed. Ignoring them entirely would let a question
    leak across the entry box that separates it from the next one.
    """
    words = page_words(page)
    heads = page_sections(page)
    head_names = frozenset(name for _, name in heads)
    boxes = harvest_white_rects(page)
    found: list[Checkbox] = []

    for row in group_rows(boxes):
        # Collapse the row into units: char-grid runs stay together, everything
        # else is a single box. Units are ordered left to right.
        units: list[tuple[str, list[Box]]] = []
        for run in split_runs(row):
            if len(run) >= 3 and all(b.w <= CELL_MAX_W for b in run):
                units.append(("grid", run))
            else:
                for b in run:
                    if b.h >= BLOCK_MIN_H and b.w > CHECKBOX_MAX_W:
                        kind = "block"      # signature, stamp, multi-line entry
                    elif b.w <= CHECKBOX_MAX_W:
                        kind = "checkbox"
                    else:
                        kind = "text"
                    units.append((kind, [b]))

        # frontier = x beyond which text is unclaimed by anything to our left
        frontier = 0.0
        for idx, (kind, run) in enumerate(units):
            nxt = units[idx + 1][1][0].x0 if idx + 1 < len(units) else 1e9
            bbox = Box(min(b.x0 for b in run), min(b.y0 for b in run),
                       max(b.x1 for b in run), max(b.y1 for b in run))

            if kind != "checkbox":
                frontier = bbox.x1
                carry["group"] = ""       # an entry box ends any checkbox group
                carry["opts"] = []
                continue

            # text sitting between the frontier and this box is a NEW question
            q, q_raw = probe_left(words, bbox, frontier,
                                  FIRST_LEFT_LIMIT if idx == 0 else LEFT_LIMIT,
                                  head_names)
            sect = section_for(bbox.y0, heads)
            if not q and idx == 0 and bbox.x0 <= HEAD_MARGIN_X:
                # a row that opens at the page margin carries its question above it
                above = probe_above(words, bbox)
                if above and above != sect:
                    q = q_raw = above
            if q and not _same_question(q, carry):
                carry["group"] = q
                carry["mode"] = select_mode_of(q_raw)
                carry["opts"] = []
            opt, end = probe_right(words, bbox, nxt)
            found.append(Checkbox(
                id="", page=pno, label=opt, rect=bbox.as_list(),
                section=sect, group=carry.get("group", ""),
                select_mode=carry.get("mode", ""), row_y=round(bbox.y0, 1),
            ))
            # remembered so the next row can tell a real question from these options
            carry.setdefault("opts", []).append(opt)
            frontier = max(end, bbox.x1)

    return found


def flag_urdu_mirrors(boxes: list[Checkbox]) -> None:
    """This form prints an Urdu column on the right that repeats some tick boxes
    verbatim. They are the same datum drawn twice, so flag the right-hand copy and read
    each answer once. The copy is recognisable by having no option text of its own -
    the Urdu beside it is vector outlines, not text - while sitting on the same row as
    a labelled box of the same width.
    """
    for f in boxes:
        if f.label or f.mirror:
            continue
        fw = f.rect[2] - f.rect[0]
        for g in boxes:
            if g is f or g.page != f.page or not g.label or g.mirror:
                continue
            if abs(g.rect[1] - f.rect[1]) <= 2.5 and abs((g.rect[2] - g.rect[0]) - fw) <= 1.5 \
                    and g.rect[2] < f.rect[0]:
                f.label = f"{g.label} (Urdu column)"
                f.group = g.group
                f.section = g.section
                f.select_mode = g.select_mode
                f.mirror = True
                break


def slug(s: str, fallback: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").lower()
    return s or fallback


def assign_ids(boxes: list[Checkbox]) -> None:
    seen = defaultdict(int)
    for f in boxes:
        # a tick box is identified by question + option, so the Yes/No pairs that repeat
        # all over the form stay distinct from each other
        name = f"{f.group}_{f.label}" if f.group else f.label
        base = f"p{f.page}_cb_{slug(name, 'unlabelled')}"
        seen[base] += 1
        f.id = base if seen[base] == 1 else f"{base}__{seen[base]}"


def main():
    doc = fitz.open(BLANK)
    boxes: list[Checkbox] = []
    for pno, page in enumerate(doc, start=1):
        boxes.extend(build_page(page, pno, {"group": ""}))
    flag_urdu_mirrors(boxes)
    assign_ids(boxes)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    payload = {
        "source": os.path.basename(BLANK),
        "page_size": [round(doc[0].rect.width, 2), round(doc[0].rect.height, 2)],
        "pages": len(doc),
        "checkboxes": [asdict(f) for f in boxes],
    }
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)

    # ------------------------------------------------------------------ summary
    live = [f for f in boxes if not f.mirror]
    per_page = defaultdict(list)
    for f in live:
        per_page[f.page].append(f)
    print(f"wrote {OUT}")
    print(f"  {len(boxes)} tick boxes ({len(live)} readable, "
          f"{len(boxes) - len(live)} Urdu-column duplicates)")
    print(f"  {'page':>6}{'boxes':>8}{'questions':>12}")
    for p in sorted(per_page):
        qs = {f.group or f"__lone__{f.id}" for f in per_page[p]}
        print(f"  {p:>6}{len(per_page[p]):>8}{len(qs):>12}")
    unl = [f for f in boxes if not f.label]
    print(f"  unlabelled options: {len(unl)}")
    for f in unl:
        print(f"    p{f.page} {f.rect}")
    ungrouped = [f for f in live if not f.group]
    print(f"  boxes with no question: {len(ungrouped)}")
    for f in ungrouped[:20]:
        print(f"    p{f.page} {f.label!r}")


if __name__ == "__main__":
    main()
