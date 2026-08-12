# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Reads **only the tick boxes** on scanned, handwritten HBL Consumer Products / Customer
Information Forms (9 pages) and reports which option was chosen for each question. No
other field is extracted — no names, dates, CNIC or free text — and that is the point of
the project, not an unfinished state. Do not add general field extraction back.

All processing is local, and no model is involved at all: a tick box is read by measuring
pen ink inside a rectangle whose position is known from the blank template.

`README.md` is the design document: it records *why* each threshold and ordering exists,
usually with the measurement that justified it. Read the relevant section before changing
tuning constants — most of them look arbitrary and are not.

## Commands

One-time setup (repo root; a `venv/` exists — activate with `venv\Scripts\activate`):

```bash
pip install -r requirements.txt
python src/build_schema.py          # REQUIRED: derives build/checkbox_schema.json (187 boxes)
cd frontend && npm install && npm run build && cd ..
```

Run the web app — **must be started from `backend/`** (`app.py` imports `jobs` as a
top-level module), or pass `--app-dir backend` from the root:

```bash
cd backend && python -m uvicorn app:app --port 8000     # http://localhost:8000
```

Frontend work: also run `npm run dev` in `frontend/` and use http://localhost:5173 (Vite
proxies `/api` to :8000). Lint with `npm run lint` (oxlint).

Pipeline from the command line:

```bash
python src/register.py Forms/Cif-form.pdf 1 2   # trailing digits = pages; omit for all
python src/read_checkboxes.py Cif-form --pages 1 2
```

`read_checkboxes.py` prints the answers and the questions worth reviewing, and writes
`build/output/Cif-form.{json,csv}`.

### Testing

There is no unit-test suite. Verification is end-to-end against the two sample forms:

```bash
python src/build_schema.py                       # 187 boxes / 56 questions, 0 unlabelled
python src/register.py "Forms/Cif-form.pdf"      # every page should print OK
python src/read_checkboxes.py Cif-form           # 49 ticked, 43/56 answered, 5 to review
python src/register.py "Forms/cif-2.pdf" && python src/read_checkboxes.py cif-2
python src/register.py "Forms/Form 3.pdf" && python src/read_checkboxes.py "Form 3"
```

`Forms/Cif-form.pdf` is a 9-page dummy-data form, `Forms/cif-2.pdf` a 3-page one, and
`Forms/Form 3.pdf` a 9-page **photographed** one — an oversized page box and visible page
curl, so it is the one that exercises both registration rescues. All nine of its pages
must register OK, with pages 1, 3 and 9 reported as `refined`. Unlike
the model-based reading this replaced, the result is **deterministic** — the same scan
always yields the same numbers, so any change in the answers is a real change, never
noise. When a schema rule changes, diff the whole schema (group/label/select_mode per
rect) against the previous build rather than eyeballing counts: the counts stayed at 187
through every fix below while a fifth of the questions were renamed or regrouped.

Coverage has been verified twice and should be re-verified the same way if the harvest
rules change: read a filled form page by page against the schema, **and** list every small
square white rect on the template that was not harvested (all 414 leftovers are
character-grid cells — dates, CNIC, IBAN, name grids — which arrive in evenly-pitched runs).

## Architecture

Three phases. Phase A runs once; B and C run per document, and the artefacts under
`build/` *are* the interface between them — there is no in-process pipeline object.

| phase | module | writes |
|---|---|---|
| A schema | `src/build_schema.py` | `build/checkbox_schema.json` |
| B register | `src/register.py` | `build/registered/<doc>/{reg,ink}_p*.png`, `alignment.json` |
| C read + assemble | `src/read_checkboxes.py` | `build/output/<doc>.{json,csv}` |

**The template is the source of truth.** `Forms/Account_Opening_Form_blank template.pdf`
is a vector PDF with a live text layer, so every fillable area is a white-filled rect
(`fill == (1,1,1)`) with its printed text beside it. Phase A harvests each tick box's
geometry, its option name (probed right), its question (probed left), its section and its
pick-one/pick-many mode. Everything downstream follows from that schema, so **it must be
rebuilt after any change to `build_schema.py` or the template**, and nothing works without
it.

Phase A still classifies the boxes it discards — character grids and entry boxes. That is
not dead code: a date grid's cells are narrow enough to pass the tick box width test, and
an entry box is what ends a running question. See README, *Character grids have to be
recognised in order to be thrown away*.

**Reading is a measurement, not a classification.** `read_checkboxes.read_page()` takes
two ink fractions per box (interior and halo) and then resolves each *question*
competitively — most ink wins, subject to `ON` and `DOMINANCE`. Never replace this with a
per-box threshold; ticks on these forms overflow into neighbouring options, which is the
exact failure competitive resolution exists to prevent. Two rules guard the edges, both
measured (README, *Things that turned out to matter*):

- a halo-only mark must be *aimed* at the box — either ink inside it
  (`HALO_MIN_INTERIOR`) or ink within `HALO_MAX_DIST` of its centre (`nearest_ink()`).
  Both tests are needed: a tick that clips the corner leaves interior ink but sits 5pt
  from the centre, while a big check mark crossing the middle leaves no interior ink at
  all. Without this a stroke merely passing nearby marks an empty box, which was the
  pipeline's main source of confidently wrong answers;
- when no option reaches `DOMINANCE`, every marked option is reported and the question is
  flagged over-ticked. Reporting nothing there is the one answer that is certainly wrong,
  and these forms really do carry three ticks on a "(Select one)" question;
- `rescue_beside_box()` claims a tick drawn *next to* a box, but only where exactly one
  option in the question has any ink near it and the siblings are clean. No per-box
  measurement can do this — a verified real mark carries less ink than verified false ones
  — so it must stay a decision across the question. It only ever fires on a question that
  would otherwise read "nothing ticked", and always returns low confidence + a review flag.

**Module layout is flat.** `src/` is not a package: modules import each other directly.
`backend/jobs.py` prepends `src/` to `sys.path` and calls `register.run()` and
`read_checkboxes.build()` / `write_outputs()` — the same entry points the CLI uses.

**Web layer.** `backend/jobs.py` runs the pipeline on a worker thread with an in-memory
`Registry`; `backend/app.py` is the FastAPI surface and serves `frontend/dist` at `/` when
built. A job's id **is** its document name, so its artefacts are naturally isolated from
every other job's — no locking. The box crop endpoint cuts from the aligned page on demand
using the schema rect; no per-box images are ever written.

**Frontend** is a single React component tree in `App.jsx`: upload → poll → questions
grouped by form section, each expandable to show every option with the actual image of its
box. No router, no state library, no CSS framework — `App.css` only.

## Invariants worth not breaking

- **Tick boxes only.** If a request implies reading text, dates or numbers, that is a
  scope change to raise, not to implement quietly.
- **Nothing leaves the machine.** No cloud API calls, no telemetry, no model of any kind.
  `build/uploads/` holds real PII and is gitignored.
- **`build/` is entirely derived** and gitignored; never commit it or hand-edit artefacts.
  `Forms/*.pdf` **is** tracked on purpose — see the comment at the top of `.gitignore`;
  never add a blanket `*.pdf` rule.
- **Nothing is silently dropped or silently corrected.** A faint, off-centre or halo-only
  mark is reported with its measurement and `needs_review`, never quietly resolved.
- **Every question is reported, answered or not.** "Nothing ticked" is a reading — all of
  its boxes were measured and none held a mark — and hiding it turns a missed answer into
  an invisible one. The UI lists every question by default; don't make "answered only" the
  default filter, and don't drop empty questions from `questions_view()` or the CLI report.
- **Results stay in page order**, grouped under the form's own section headings, because
  they are read side by side with the paper form. `read_checkboxes.in_page_order()` is the
  single sort (page → y → x) behind the box list, the question list and the CSV; the UI
  relies on that arrival order rather than sorting again. Never fall back on field-id
  order — it is alphabetical, which interleaves unrelated sections.
- **Question identity is `page + section + wording`** (`read_checkboxes.question_key()`,
  mirrored by `qKey` in `App.jsx`). Both sides must agree, or the question list and its
  per-option evidence stop matching up. Section headings repeat across pages ("For Bank
  Use Only" opens page 1 and returns on page 9), so page-scoping is what keeps them apart.
- **`pages` is a selection, not a count.** `"2"` means page 2 alone, not the first two;
  `parse_pages()` in `backend/jobs.py` owns this, and page identification depends on it.
- **A bad page must fail loudly.** Registration is gated on coverage and residual offset;
  don't relax the gate to make a page "work" — a misregistered page measures ink from the
  wrong rectangles and produces confidently wrong answers. When a page does fail, fix the
  registration, as the two rescues in `register.py` do: `render_gray(..., ref_width)`
  normalises a scan whose PDF page box is not a paper size (ORB cannot match across a 3.4x
  scale gap), and `refine_local()` absorbs the page curl in a photographed form. Both are
  inert on scans that already pass — the first snaps to no-op within 2% of the template's
  page size, the second runs only after a failure and is kept only if coverage improves.
- **Urdu-column duplicates are skipped** (`mirror` in the schema). Reading them reports the
  same answer twice, once with no option name.
