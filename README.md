# HBL Account Opening Form — checkbox extraction

Reads every **tick box** on a scanned, handwritten HBL Consumer Products / Customer
Information Form and reports which option was chosen for each question. Nothing else is
extracted: no names, no dates, no CNIC, no free text.

**All processing is local.** The forms contain customer PII, so nothing is sent to a
cloud API — and in fact nothing is sent to a model at all. A tick box is read by
measuring pen ink inside a known rectangle, which is arithmetic over pixels.

---

## The idea

`Forms/Account_Opening_Form_blank template.pdf` is a **true vector PDF with a live text
layer** — not a scan. It therefore tells us, exactly and for free:

* where every tick box is (each fillable area is a white-filled rectangle,
  `fill == (1,1,1)`; printed rules, shading and the Urdu — which is drawn as vector
  outlines, not text — use other colours, so one colour test separates input from
  printing)
* what each option is called (the text printed to its right)
* which boxes belong to which question (the text printed to the left of the first one,
  or above it when the row starts at the page margin)
* whether the question is pick-one or pick-many, from the form's own
  "(Select all that apply)" wording

So a scan is **aligned onto the template**, and each box is then read from a rectangle
that is known before the scan is ever opened. There is no layout to work out, no OCR
to misattribute a value, and no model to invent one.

That yields **187 tick boxes across 56 questions**, on pages 1, 2, 3, 5 and 9. (Pages 4,
6, 7 and 8 of the form carry no tick boxes at all.)

Coverage was checked twice, and the two checks agree. Every page of a filled form was
read by eye against the schema, question by question; and every white rect on the
template that is small and roughly square was listed and matched against what was
harvested. The 414 leftovers are all character-grid cells — the date, CNIC, IBAN and
name grids, which arrive in evenly-pitched runs — so no tick box on this form is
missing.

---

## Pipeline

| step | script | output |
|---|---|---|
| 1. derive the tick box schema from the blank template | `src/build_schema.py` | `build/checkbox_schema.json` (187 boxes, 0 unlabelled) |
| 2. align each scan page to the template, isolate pen ink | `src/register.py` | `build/registered/<doc>/{reg,ink}_p*.png`, `alignment.json` |
| 3. measure every box, resolve every question, write the answers | `src/read_checkboxes.py` | `build/output/<doc>.{json,csv}` |

Step 1 is run once, after which the schema is reused for every form.

### Web layer

`backend/jobs.py` runs the pipeline on a worker thread — alignment takes seconds per
page, so an HTTP request should not wait for it. Each upload becomes a job whose id is
also its document name, so all of its artefacts stay isolated from every other job's.
Progress is real, not a timer: each stage reports through a callback, weighted by where
the time actually goes (alignment is ~88% of it).

`backend/app.py` exposes it, and serves `frontend/dist` at `/` when that exists.

| method | path | purpose |
|---|---|---|
| POST | `/api/extract` | upload a form (`file`, `pages`), returns a job id |
| GET | `/api/jobs/{id}` | progress while running, the result when done |
| GET | `/api/jobs/{id}/pages/{n}/preview.png` | the aligned page |
| GET | `/api/jobs/{id}/boxes/{fid}/crop.png` | the tick box a reading came from |
| GET | `/api/jobs/{id}/download.{json,csv}` | the assembled answers |
| DELETE | `/api/jobs/{id}` | delete the upload and its artefacts |
| GET | `/api/health` | schema readiness |

`pages` is a **selection, not a count**: `2` reads page 2 on its own, `1,3` reads those
two, `2-4` a range, and `all` (or omitting it) the whole document. A selection is not the
same as a prefix, which matters for page identification: each page is matched using its
real position in the scan, so asking for page 2 alone tries it against template page 2
rather than page 1. `src/register.py form.pdf 2` does the same from the command line.

The crop endpoint cuts the box out of the aligned page live rather than saving one image
per box. The rectangle is known exactly, so there is nothing to store — and the crop
carries a wide right-hand margin on purpose: a bare 11pt square tells a reviewer nothing,
what settles the question is the box together with the option printed beside it.

## Run the web app

One-time setup:

```bash
pip install -r requirements.txt
python src/build_schema.py            # derives the 187-box schema from the blank template
cd frontend && npm install && npm run build && cd ..
```

Then, from the **`backend/` directory**:

```bash
cd backend
python -m uvicorn app:app --port 8000
```

Open <http://localhost:8000>. FastAPI serves the built UI itself, so this one command is
the whole app. No Ollama, no model downloads, no GPU.

Working on the frontend? Run `npm run dev` in `frontend/` as well and use
<http://localhost:5173> instead — Vite proxies `/api` to port 8000 and hot-reloads.

> Run uvicorn from `backend/`, or pass `--app-dir backend` from the project root.
> `app:app` has to be importable, and it imports `jobs` from the same folder.

## Run the pipeline from the command line

```bash
python src/register.py Forms/Cif-form.pdf        # trailing digits select pages: `... 1 2`
python src/read_checkboxes.py Cif-form           # --pages 1 2 to read a subset
```

`read_checkboxes.py` prints the answers, the questions worth reviewing, and writes
`build/output/Cif-form.{json,csv}`.

---

## Things that turned out to matter

**Tick boxes are decided per question, not per box.** Ticks are drawn far larger than the
11pt box and spill across neighbours, so an absolute threshold marks several options per
question. Each question is resolved competitively instead: most ink wins, provided it
holds ≥55% of the group's total ink. If any option was struck through its interior,
interiors decide and the halo measurements are discarded — otherwise the halos of
*losing* options pick up bleed from nearby handwriting and out-vote a clear winner.

Two measurements are taken per box because ticks arrive two ways: some pass straight
through the interior, others hook in from outside and barely clip it. The interior is the
trustworthy signal, the halo the sensitive one.

**But a halo mark must be aimed at the box, not merely near it.** Handwriting on these
forms throws long strokes across the page, and a box that sits under one collects halo ink
without ever being filled: on the first sample form five *empty* boxes — Tracker Installed,
Ready Delivery, two Customer's Declaration lines and the branch verification Yes — scored
0.031–0.049 in the halo and every one was reported as ticked.

What separates a mark from a passer-by is where the ink is, and a real mark shows its aim
in one of two ways. Every tick verified against the paper across the three sample forms:

| option | interior | nearest ink to box centre | |
|---|---|---|---|
| Email (Cif-form p2) | 0.0271 | 4.6pt | clips the corner |
| Manufacturing (Cif-form p2) | 0.0243 | 5.0pt | clips the corner |
| Positive (Form 3 p9) | 0.0183 | 5.2pt | clips the corner |
| a. Key Fact Sheet (Form 3 p5) | **0.0000** | **2.9pt** | crosses near the middle |
| b. Details of Fees (Form 3 p5) | **0.0000** | **3.0pt** | crosses near the middle |

Against those, 12 verified-empty boxes have an interior of *exactly* zero **and** their
nearest ink 4.7pt or further away. So a halo mark counts when the pen either got inside
the box or came within 4pt of its centre — the box is 11pt wide, so that is ink touching
it rather than passing by. Neither test works alone: requiring interior ink lost the two
Form 3 declaration ticks, where a big check mark crosses the box corner and the 1.3pt
inset trims away the only pixels it left; requiring closeness lost the three corner clips.
Before this, false ticks were the pipeline's main source of confidently wrong answers.

**A mark drawn beside the box is claimed by competition, not by measurement.** Some people
tick next to a box rather than in it — the check mark sits low and left, and only its
rising arm reaches the box, or it misses entirely. Nothing measured *at the box* can tell
that from a stray stroke, because the two populations overlap on every per-box number
there is. Verified against the paper across four forms:

| | nearest ink | halo | ink px within 10pt |
|---|---|---|---|
| **real** "House" (Form 4 p1) | 9.5pt | 0.023 | **36** |
| **real** "Credit Card" (Form 4 p3) | 6.1pt | 0.126 | 688 |
| false "Co-Borrower No" (Cif-form p3) | 7.9pt | 0.027 | 132 |
| false "Relationship Other" (Cif-form p3) | 5.0pt | 0.095 | 615 |

The real House mark carries *less* ink than either false one, so distance, ink fraction and
ink mass all fail. What separates them is the question rather than the box: a mark aimed at
an option leaves its siblings untouched, while a stray stroke wandering through a row
lights up two or more of them. So the rescue is competitive — it fires only when exactly
one option in a question has any ink near it at all and every other option is completely
clean, the mark is within 10pt of the box centre, and it is a mark rather than a speck
(halo ≥ 0.010; the stray digit that sits 9.8pt from Form 4's "Regular" box measures 0.001).

It never overrules a reading — it applies only where the answer would otherwise be
"nothing ticked" — and what it produces is always low confidence and flagged *"the mark is
beside the box, not on it — confirm the option"*. Across the four sample forms it claims
exactly two boxes, both verified correct, and changes nothing else. It cannot help a lone
tick box, which has no siblings and therefore no competition to win; those stay unticked.

**When no option dominates, every mark is reported — not none of them.** The dominance
rule exists to suppress spill-over from an oversized tick, and it does that when there is
a winner to spill from. When there is not, the question was genuinely marked more than
once, and reporting nothing is the one answer that is certainly wrong, because the ink is
on the page. The sample forms are full of this: `cif-2` has all three of Account,
Customer Information and Customer Information Update ticked on a "(Select one)" question,
both Regular and Consumer Only on Purpose of CIF, and all three of Postal, Email and SMS
on Mode of Communication. Each is now reported in full and flagged *"more than one option
ticked in a pick-one question"*, which is what a reviewer needs to see; previously they
came back silently empty.

**"Nothing ticked" is a reading, not an absence.** Every question is reported, answered or
not, because a question nobody filled in looks exactly like an answer that was missed
until someone is shown both. 13 of the 56 questions on the sample form are unticked, and
they are listed alongside the rest rather than filtered out.

**The question is the text to the left, but the left probe is easily fooled**, in two ways
that both invent a question that is not on the form and split one real question in half:

* A wrapped question label is read again on its second line — page 2 prints
  "Employment/" and then "Business Type" beneath it at the same margin — so the probe sees
  only the tail. That split one 9-option pick-one into two, and two halves each elect their
  own winner, turning a double tick into two valid-looking answers instead of one
  over-ticked question.
* An option sitting a few points lower than its siblings starts a new row, so the probe
  sweeps left across the options already claimed and reports *their* printed words as a
  question: "Other (Please specify)" became a question called "Import/Export Manufacturing
  Agriculture Trading" — the four options next to it.

`_same_question()` rejects both: text that is the tail of the current question, or that is
exactly the words of options already claimed, is not a new question.

**A question can also be printed *above* its options**, and then there is nothing to the
left at all. Page 3 prints "What would you like to apply for? (Please select)" and puts
Credit Card / Personal Loan / Ready Cash / Car Loan on the next line, starting at the page
margin — so all four were inherited by the question above them, the HBL Digital Banking
Yes/No, which both hid a real question and gave that one six options. The above-probe that
fixes it is deliberately narrow: it runs only for a row that opens with a tick box at the
page margin, because the line above an arbitrary tick box is usually the previous row's
own fields ("Designation", "Nearest Landmark", "Branch Code") and a general above-probe
invents questions that are not on the form.

**An option label ends at a 4pt gap.** Measured over every option on this form, the widest
gap *inside* a real label is 1.95pt ("Parent Ownership", "Armed Forces") and nothing at all
falls between 2 and 6pt. The single gap above that is 6.89pt, on page 9, where the "No" of
*Landline Exception Required* is followed by the next question — "Basic Applicant's Salary
is Credited in HBL A/c:" — printed on the same row. The old 11pt rule swallowed that
question into the option label, so page 9 reported one four-option question instead of two
Yes/No ones, and a whole question was invisible. 4pt sits in the empty band between the two
populations.

**A section heading is not a question, except when it is.** Page 3's "Car Loan Category"
row sits close enough under its own "Car Loan" heading that both lines land in the probe
window, naming the question "Car Loan Car Loan Category". But the heading cannot simply be
dropped: on the same page the "Credit Card" row prints its five card options with nothing
to their left *but* that heading, and dropping it handed all five options to the previous
question. So a heading is discarded only when the row has a label of its own to fall back
on — and a row whose own text is a bare parenthetical, like page 3's "(Mobile Banking,
Internet Banking and Direct Transfer)…", counts as having none, since an opening bracket
says the stem is missing.

**How far left to look depends on which box it is.** The first tick box of a row has
nothing else on that row to confuse the probe, so whatever is printed to its left is its
question — and these questions are long: "Is the customer a Politically Exposed Person
(PEP) or a Family Member/Close Relative/Associate of a PEP?" runs 415pt before its Yes box,
and a 300pt window truncated it to "Person (PEP) or a Family Member/…". Later boxes on the
row keep the tighter window, because for them the text further left belongs to options
already claimed.

**A section heading is text on the form's own heading strip.** Styling does not identify
one: requiring teal *and* bold leaves whole blocks unsectioned, because "Residential
Address", "Work Address" and "Permanent Address" are bold but grey while "Financial
Supporter Details for Housewives" is teal but not bold. Relaxing to a size threshold
instead loses "For Bank Use Only" at 10pt and promotes the two document-title lines into
sections. What actually separates a heading from the title is the pale strip printed
behind it — and the title has none. The strip test needs one guard: input grids sit on the
same strips and print placeholder glyphs inside their cells, so the IBAN's `P K` and
`H A B B 0` become sections unless headings are also required to start at the page margin
(x0 27–41; the glyphs are indented to 72–320). Page 4 still needs the teal-and-bold test as
well — its headings carry no strip, and `UNDERTAKING` is centred.

**Character grids have to be recognised in order to be thrown away.** A date grid's cells
are ~11pt wide, which is inside the width that identifies a tick box, so without the
even-pitch run test every `D D M M Y Y Y Y` cell on the form would be harvested as its own
tick box. Entry boxes matter for a second reason: one ends whatever question was running,
so an entry box sitting between two questions is what stops the first question's name
leaking onto the second one's options.

**Printed rules must be stripped from the ink layer.** Box borders survive the template
subtraction as 1px slivers wherever registration is off by a pixel. A table rule 116pt wide
leaves ~480 such pixels — more ink than a real tick — so an empty box reads as marked.
Handwriting contains no 80px-long run that is only a few pixels thick, which makes the two
separable on shape alone.

**A scan's page box is not a paper size.** Registration renders both the template and the
scan at a fixed dpi and matches ORB features between them — which silently assumes the two
pages describe the same piece of paper. Some scanner apps write one PDF point per image
pixel instead of fitting the image to a paper size: `Forms/Form 3.pdf` is a 2019×2944
**point** page — 28 by 41 inches — carrying an image barely larger than one whose page is
595×842pt. Rendered at the same dpi it comes out 3.4× the template's size, and ORB's
pyramid spans 3.58× (`nlevels=8, scaleFactor=1.2`), so the two images share almost no
feature scales. Every page of that form failed: 8, 10 and 30 inliers against a gate of 25.
Rendering each scan page to the template's width in points instead fits 119, 71 and 372.
A page already within 2% of the template's size is left alone, so this cannot perturb a
scan that was registering correctly.

**A photographed form is not flat.** A homography maps one plane onto another, and paper
lying on a desk curls. The failure is not a global one and the global numbers do not show
it: page 9 of that same form fitted to 0.16px of residual overall while the bottom band of
it found only 13% of its printing. So a page that fails the gate gets one rescue pass —
a grid of tiles, each phase-correlated against the template to give a local shift, the
silent tiles filled from their neighbours and the whole field smoothed, then applied as a
displacement map. It lifted the three failing pages from 0.775/0.777/0.780 coverage to
0.874/0.881/0.894, and page 9's readings then verified 9 out of 9 against the paper.

Two things keep that from becoming a way to launder a bad page: it runs **only** on a page
that has already failed, and its result is kept **only** if coverage measurably improves.
Neither sample scan that registered cleanly is touched by it, and both still produce
byte-identical output.

**A bad page must fail loudly.** A misregistered page does not produce slightly wrong
data, it measures ink from the wrong rectangles. Every page is gated on coverage (≥0.80 of
template printing found underneath) and residual offset (≤4px), and every box on a page
that fails is flagged regardless of its own score. Note that the obvious metrics are the
wrong ones: IoU reads 0.18 on a page aligned to 0.15px, and inlier count says how confident
the fit was, not how correct — page 2 of the sample has 29 inliers and aligns to 1.0px.

**Page order is verified, not assumed.** Each page is matched against the template it is
expected to be, and only if that fails is the full search run. Scoring candidates by raw
descriptor matches does *not* work (it assigned scan page 2 to template page 6); the score
must be RANSAC-verified inliers. Tested against a scan with pages 1–2 swapped, page 9
removed and page 4 rotated 180°: the swap was detected and recovered, the missing page
flagged, and the upside-down page silently corrected — ORB is rotation-invariant, so the
homography absorbs the flip.

**The Urdu column repeats some boxes.** The form prints an Urdu column on the right that
duplicates a few tick boxes verbatim. They are the same datum drawn twice, so the
right-hand copy is flagged at schema time and skipped when reading — otherwise the same
answer is reported twice, once with no option name.

---

## Output

**Everything comes out in the order the form prints it** — down each page, then left to
right across each row, under the form's own section headings. That is not presentation
polish: the output is checked against the paper form by a human reading top to bottom, and
the natural alternative, field-id order, is alphabetical. It put page 3's "Advance
Booking" above "Car Loan Category" and scattered the four Car Loan questions across three
different places in the list, so verifying a page meant hunting for each question instead
of following it down the page. Position is carried on every record (`page`, `y`, `x`) and
one ordering function is applied to the box list, the question list, the CSV and the UI,
so the four cannot drift apart.

`build/output/<doc>.json` carries two views of the same reading:

* `checkboxes` — one record per box: `option`, `question`, `ticked`, `score`,
  `interior`, `halo`, `measured_from`, `confidence`, `select_mode`, `page_problems`,
  `needs_review`, and a `note` when a box was measured and rejected ("ink around the box
  but none inside it — not a mark").
* `questions` — one record per question, **including the ones nothing was ticked on**:
  the options it offers, which were ticked (`answer` is empty for "nothing ticked"), and
  a `note` when the reading is doubtful. This is how a form is actually read, and it is
  where the interesting failure shows up: two ticks in a pick-one question is one
  over-ticked question, not two independently plausible boxes.

`<doc>.csv` is the per-box records flattened for review in Excel.

Nothing is silently dropped or silently corrected. A box whose mark was faint, off-centre,
or seen only in the halo is reported with its measurement attached, so a human looks at a
short list instead of the whole form.
