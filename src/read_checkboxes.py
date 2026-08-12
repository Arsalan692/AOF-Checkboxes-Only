"""
Phase C - read the tick boxes, and assemble the answer set.

Tick boxes are read with computer vision, not with a model. Every box has a known
rectangle in template coordinates (Phase A) and the scan has been warped into those
coordinates with the printed form subtracted away (Phase B), so the question "was this
box marked?" reduces to "how much pen ink is inside this rectangle?" - which is a
measurement, not a guess. Nothing here is probabilistic and nothing leaves the machine.

Method: measure ink inside each box interior on the registered ink layer, then resolve
each *question* competitively - the option with the most ink wins. Competitive
resolution is what makes this robust to the two things that actually go wrong on these
scans:

  * ticks are drawn far larger than the box and spill over neighbouring options, so an
    absolute per-box threshold produces several "ticked" boxes per question;
  * a light tick can fall below any threshold high enough to reject speckle, so a fixed
    cut loses real answers.

Questions the form marks "(Select all that apply)" are scored independently instead.

Outputs: build/output/<doc>.json and <doc>.csv
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import defaultdict

import cv2
import numpy as np

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "build", "checkbox_schema.json")
DPI = 300
S = DPI / 72.0

INSET = 1.3        # pt trimmed off each edge so the printed border is excluded
HALO = 4.0         # pt of margin added around the box for the second measurement
ON = 0.030         # ink fraction that counts as a mark (calibrated: empty boxes
                   # measure 0.000 once the ink layer is denoised, marked ones 0.024+)
DOMINANCE = 0.55   # winner must hold this share of its question's total ink
# A mark rescued by the halo must be aimed at the box, not merely near it. Handwriting on
# these forms throws long strokes across the page, and a box that sits under one collects
# halo ink without ever being filled - on the sample form five *empty* boxes (Tracker
# Installed, Ready Delivery, two Customer's Declaration lines, the branch verification
# Yes) scored 0.031-0.049 in the halo and were all reported as ticked.
#
# What separates the two is aim, and a mark can show its aim in either of two ways. Every
# real tick verified against the paper across the three sample forms:
#
#   option                          interior    nearest ink to centre
#   Email (Cif-form p2)               0.0271          4.6 pt      clips the corner
#   Manufacturing (Cif-form p2)       0.0243          5.0 pt      clips the corner
#   Positive (Form 3 p9)              0.0183          5.2 pt      clips the corner
#   a. Key Fact Sheet (Form 3 p5)     0.0000          2.9 pt      crosses near the middle
#   b. Details of Fees (Form 3 p5)    0.0000          3.0 pt      crosses near the middle
#
# ...against 12 verified-empty boxes, every one of which has an interior of *exactly* zero
# AND its nearest ink 4.7pt or further away. So a halo mark counts when the pen either got
# inside the box or came within 4pt of its centre - the box is 11pt wide, so that is ink
# touching it rather than passing by. Requiring interior ink alone lost the two Form 3
# declaration ticks; requiring closeness alone lost the three corner clips.
HALO_MIN_INTERIOR = 0.008
HALO_MAX_DIST = 4.0
INK_SEARCH_PT = 14.0     # how far to look for the nearest ink before giving up

# --- rescuing a mark drawn beside the box -------------------------------------
# Some people tick next to a box rather than in it: the check mark sits low and left and
# only its rising arm reaches the box, or misses entirely. Nothing measured *at the box*
# can tell that from a stray stroke - the two populations overlap on every per-box number
# there is. Verified against the paper across four forms:
#
#   real "House" (Form 4 p1)          9.5pt away, halo 0.023,  36 ink px within 10pt
#   real "Credit Card" (Form 4 p3)    6.1pt away, halo 0.126, 688 px
#   false "Co-Borrower No" (Cif-form) 7.9pt away, halo 0.027, 132 px
#   false "Relationship Other"        5.0pt away, halo 0.095, 615 px
#
# The real House mark carries *less* ink than either false one, so distance, ink fraction
# and ink mass all fail to separate them. What does separate them is the question, not the
# box: a mark aimed at an option leaves its siblings untouched, while a stray stroke that
# wanders through a row lights up two or more of them. So this rescue is competitive, and
# only fires when exactly one option in a question has any ink near it at all and every
# other option is completely clean.
#
# It never overrules a reading - it applies only where the answer would otherwise be
# "nothing ticked" - and what it produces is always low confidence and flagged, because a
# mark outside the box is a judgement a human should confirm.
RESCUE_MAX_DIST = 10.0    # the winning mark must be within this of the box centre (House: 9.5)
RESCUE_MIN_HALO = 0.010   # ...and be a mark, not a speck (House: 0.023; a stray digit: 0.001)
RESCUE_MIN_OPTIONS = 2    # a lone tick box has no siblings, so it has no competition to win


def load_schema() -> dict:
    if not os.path.exists(SCHEMA):
        raise FileNotFoundError(
            f"{SCHEMA} is missing - run `python src/build_schema.py` first")
    with open(SCHEMA, encoding="utf-8") as fh:
        return json.load(fh)


def ink_fraction(ink: np.ndarray, rect, inset=INSET) -> float:
    x0 = int(round((rect[0] + inset) * S))
    y0 = int(round((rect[1] + inset) * S))
    x1 = int(round((rect[2] - inset) * S))
    y1 = int(round((rect[3] - inset) * S))
    h, w = ink.shape
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, x1), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float(np.count_nonzero(ink[y0:y1, x0:x1])) / ((x1 - x0) * (y1 - y0))


def score_box(ink: np.ndarray, rect) -> tuple[float, float]:
    """(interior, halo) ink fractions.

    Two measurements are needed because ticks on these forms are drawn much bigger
    than the 11pt box: some pass straight through the interior, others hook in from
    outside and barely clip it. The interior is the trustworthy signal, the halo the
    sensitive one.
    """
    inner = ink_fraction(ink, rect, INSET)
    halo = ink_fraction(ink, [rect[0] - HALO, rect[1] - HALO,
                              rect[2] + HALO, rect[3] + HALO], 0.0)
    return inner, halo


def nearest_ink(ink: np.ndarray, rect, radius: float = INK_SEARCH_PT) -> float:
    """Distance in points from the centre of the box to the nearest pen pixel.

    This is the "was the mark aimed here?" measurement. A tick drawn on a box reaches its
    middle even when it overshoots the border; a stroke travelling past the box does not.
    """
    cx = (rect[0] + rect[2]) / 2 * S
    cy = (rect[1] + rect[3]) / 2 * S
    r = int(radius * S)
    y0, x0 = max(0, int(cy - r)), max(0, int(cx - r))
    win = ink[y0:int(cy + r), x0:int(cx + r)]
    ys, xs = np.nonzero(win)
    if len(ys) == 0:
        return radius
    return float(np.hypot(xs + x0 - cx, ys + y0 - cy).min() / S)


def read_page(boxes, ink: np.ndarray) -> dict:
    boxes = [b for b in boxes if not b["mirror"]]
    for f in boxes:
        f["_in"], f["_halo"] = score_box(ink, f["rect"])
        f["_dist"] = nearest_ink(ink, f["rect"])

    groups: dict[str, list] = defaultdict(list)
    for f in boxes:
        groups[f["group"] or f"__lone__{f['id']}"].append(f)

    out = {}
    for members in groups.values():
        multi = any(m["select_mode"] == "many" for m in members)

        # Choose one measurement for the whole question. If any option was struck
        # through its interior, interiors settle it and halos are ignored - halos of
        # the losing options pick up bleed from adjacent handwriting and can otherwise
        # out-vote a clear winner.
        use_halo = max(m["_in"] for m in members) < ON
        for m in members:
            m["_s"] = m["_halo"] if use_halo else m["_in"]

        total = sum(m["_s"] for m in members)
        best = max(m["_s"] for m in members)
        # Does one option carry the question on its own? If so the others are spill-over
        # from its oversized tick and are suppressed. If not, the question was genuinely
        # marked more than once and every mark is reported - reporting nothing would be
        # the one answer that is certainly wrong, because the ink is there on the page.
        dominant = best / max(total, 1e-9) >= DOMINANCE
        pick_one = not multi and len(members) > 1

        for m in members:
            s = m["_s"]
            aimed = m["_dist"] <= HALO_MAX_DIST or m["_in"] > HALO_MIN_INTERIOR
            marked = s >= ON and (not use_halo or aimed)
            checked = bool(marked and (s == best or not (pick_one and dominant)))

            note = ""
            if checked:
                # a mark seen only in the halo never touched the box squarely, so it may
                # belong to a neighbour - surface that for review
                conf = "high" if not use_halo and s / max(total, 1e-9) > 0.75 else "low"
            else:
                conf = "low" if marked else "high"
                if s >= ON and not marked:
                    note = (f"ink passes {m['_dist']:.1f}pt away and none is inside the "
                            f"box - not a mark on it")

            out[m["id"]] = {
                "field": m["id"], "page": m["page"], "section": m["section"],
                "question": m["group"], "option": m["label"],
                "ticked": checked, "score": round(s, 4),
                "interior": round(m["_in"], 4), "halo": round(m["_halo"], 4),
                "confidence": conf, "measured_from": "halo" if use_halo else "interior",
                "ink_distance": round(m["_dist"], 1),
                "select_mode": m["select_mode"] or ("many" if multi else "one"),
                "note": note,
                # where the box sits on the page, so every consumer can put the results
                # back in the order they are printed in
                "y": round(m["row_y"] or m["rect"][1], 1), "x": round(m["rect"][0], 1),
            }

        rescue_beside_box(members, out)
    return out


def rescue_beside_box(members: list[dict], out: dict) -> None:
    """Claim a mark drawn beside a box when only one option could possibly own it.

    Runs after a question has come back with nothing ticked. See RESCUE_* above for why
    this has to be decided across the question rather than at any one box.
    """
    if len(members) < RESCUE_MIN_OPTIONS:
        return
    if any(out[m["id"]]["ticked"] for m in members):
        return

    near = [m for m in members if m["_dist"] < INK_SEARCH_PT]
    if len(near) != 1:
        return                              # nothing near it, or the ink is ambiguous
    m = near[0]
    if m["_dist"] > RESCUE_MAX_DIST or m["_halo"] < RESCUE_MIN_HALO:
        return                              # too far away, or too faint to be a mark

    rec = out[m["id"]]
    rec["ticked"] = True
    rec["confidence"] = "low"
    rec["rescued"] = True
    rec["note"] = (f"the only mark on this question sits {m['_dist']:.1f}pt beside this "
                   f"box rather than on it")


def in_page_order(records):
    """Records as the form reads: down the page, then left to right across each row.

    Not an aesthetic choice. The output is checked against the paper form by a human
    working top to bottom, and anything else - id order, which is alphabetical - forces
    them to hunt for each question instead of following the page.
    """
    return sorted(records, key=lambda z: (z["page"], z["y"], z["x"]))


def measure(regdir: str, pages: list[int] | None = None) -> dict:
    """Read every tick box on every page present in `regdir`."""
    schema = load_schema()
    by_page = defaultdict(list)
    for f in schema["checkboxes"]:
        by_page[f["page"]].append(f)

    results = {}
    for pno in sorted(by_page):
        if pages is not None and pno not in pages:
            continue
        path = os.path.join(regdir, f"ink_p{pno}.png")
        if not os.path.exists(path):
            continue
        ink = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if ink is None:
            continue
        results.update(read_page(by_page[pno], ink))
    return results


# ------------------------------------------------------------------ assembling
def question_key(r: dict) -> str:
    """Identity of the question a box belongs to. Scoped by page and section as well as
    by wording, so that a question repeated elsewhere on the form - "For Bank Use Only"
    runs on both page 1 and page 9 - stays two questions rather than one merged pair.
    The UI groups on the same key, so the two views cannot drift apart.
    """
    return f"{r['page']}|{r['section']}|{r['question'] or r['option']}"


def questions_view(records: list[dict]) -> list[dict]:
    """One entry per question rather than per box - which is how a form is actually
    read. A question with two ticks in a pick-one is the interesting failure, so it is
    reported as one over-ticked question instead of two independently plausible boxes.

    Every question is emitted, answered or not. A question nobody filled in is a real
    reading - "nothing ticked" - and it is the one a reviewer most needs to see, because
    a missed answer looks exactly like an unanswered question until someone checks.
    """
    order: list[str] = []
    groups: dict[str, list] = defaultdict(list)
    for r in in_page_order(records):
        key = question_key(r)
        if key not in groups:
            order.append(key)
        groups[key].append(r)

    out = []
    for key in order:
        members = groups[key]
        picked = [m for m in members if m["ticked"]]
        head = members[0]
        mode = head["select_mode"]
        note = ""
        if mode == "one" and len(picked) > 1:
            note = "more than one option ticked in a pick-one question"
        elif any(p.get("rescued") for p in picked):
            note = "the mark is beside the box, not on it - confirm the option"
        elif picked and any(p["confidence"] == "low" for p in picked):
            note = "faint or off-centre mark - check the scan"
        out.append({
            "page": head["page"],
            "section": head["section"],
            "question": head["question"] or head["option"],
            # a box the form prints with no question beside it - a column header on
            # page 9, a consent line on page 5. It has no options to choose between,
            # so it answers "ticked" rather than naming one.
            "standalone": not head["question"],
            "select_mode": mode,
            "options": [m["option"] for m in members],
            "answer": [p["option"] for p in picked],
            "needs_review": bool(note),
            "note": note,
        })
    return out


def build(doc: str, pages: list[int] | None = None) -> dict:
    """Assemble one result for a document already registered under build/registered/<doc>."""
    regdir = os.path.join(ROOT, "build", "registered", doc)
    boxes = measure(regdir, pages)

    align_path = os.path.join(regdir, "alignment.json")
    align = json.load(open(align_path, encoding="utf-8")) if os.path.exists(align_path) else {}
    page_ok = {p["template_page"]: p for p in align.get("pages", [])}

    records = []
    for r in in_page_order(boxes.values()):
        pinfo = page_ok.get(r["page"])
        # A misregistered page does not read slightly wrong, it measures ink from the
        # wrong rectangles - so every box on it is suspect regardless of its own score.
        problems = [] if (pinfo is None or pinfo["ok"]) else list(pinfo["problems"])
        rec = dict(r)
        rec["page_problems"] = problems
        rec["needs_review"] = bool(problems or (r["ticked"] and r["confidence"] == "low"))
        records.append(rec)

    return {
        "document": doc,
        "checkboxes": records,
        "questions": questions_view(records),
        "alignment": list(page_ok.values()),
        "pages_read": sorted({r["page"] for r in records}),
    }


def write_outputs(doc: str, data: dict) -> tuple[str, str]:
    outdir = os.path.join(ROOT, "build", "output")
    os.makedirs(outdir, exist_ok=True)

    jpath = os.path.join(outdir, f"{doc}.json")
    with open(jpath, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)

    # One row per tick box, because that is the reviewable unit; the question view is
    # a summary of these rows and would lose the per-box evidence.
    cpath = os.path.join(outdir, f"{doc}.csv")
    cols = ["page", "section", "question", "option", "ticked", "select_mode",
            "score", "interior", "halo", "ink_distance", "measured_from", "confidence",
            "needs_review", "note", "field"]
    with open(cpath, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in data["checkboxes"]:
            w.writerow(r)
    return jpath, cpath


def report(data: dict) -> None:
    recs = data["checkboxes"]
    ticked = [r for r in recs if r["ticked"]]
    review = [q for q in data["questions"] if q["needs_review"]]
    answered = [q for q in data["questions"] if q["answer"]]

    print(f"\n{'':-<76}")
    print(f"{len(recs)} tick boxes read on page(s) "
          f"{', '.join(str(p) for p in data['pages_read']) or '-'}"
          f" | {len(ticked)} ticked | {len(answered)}/{len(data['questions'])} questions answered")

    bad = [p for p in data["alignment"] if not p["ok"]]
    if bad:
        print("\nALIGNMENT PROBLEMS:")
        for p in bad:
            print(f"  template p{p['template_page']}: {', '.join(p['problems'])}")

    # Every question, answered or not, in the order the form prints them and under the
    # form's own headings: this list is read side by side with the paper copy, so it has
    # to follow it down the page. "Nothing ticked" is a reading, not an absence - a
    # question that was skipped looks identical to one that was missed until a human is
    # shown both.
    print("\nANSWERS:")
    page = section = None
    for q in data["questions"]:
        if q["page"] != page:
            page, section = q["page"], None
            print(f"\n  {'':=<74}\n  PAGE {page}")
        if q["section"] != section:
            section = q["section"]
            print(f"\n  -- {section or 'Other'} " + "-" * max(0, 68 - len(section or 'Other')))
        if q["answer"]:
            ans = "Ticked" if q["standalone"] else ", ".join(q["answer"])
        else:
            ans = "-- nothing ticked --"
        print(f"    {q['question'][:46]:<48} = {ans[:42]}"
              f"{'   <- review' if q['needs_review'] else ''}")

    if review:
        print(f"\nTO REVIEW ({len(review)}):")
        for q in review:
            print(f"  p{q['page']:<2} {q['question'][:46]:<48} {q['note']}")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Read the tick boxes on a registered scan")
    ap.add_argument("doc", nargs="?", default="Cif-form",
                    help="document name under build/registered/")
    ap.add_argument("--pages", type=int, nargs="*", help="template pages to read")
    a = ap.parse_args()

    data = build(a.doc, a.pages)
    j, c = write_outputs(a.doc, data)
    report(data)
    print(f"\nwrote {os.path.relpath(j, ROOT)} and {os.path.relpath(c, ROOT)}")
