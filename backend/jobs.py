"""
Job runner for the checkbox pipeline.

Alignment is seconds-to-a-minute per page, not milliseconds, so an HTTP request still
should not wait for it. Uploads therefore create a job that runs on a worker thread
while the browser polls for progress. Each job gets its own document name, so every
artefact it writes (build/registered/<job>, build/output/<job>.*) is naturally isolated
from every other job's - no locking needed.

Progress is real, not a timer: each stage reports through a callback, and the stage
weights below reflect where the time actually goes (registration dominates - measuring
ink in 187 rectangles is nearly free by comparison).
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field

import fitz

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

BUILD = os.path.join(ROOT, "build")
UPLOADS = os.path.join(BUILD, "uploads")

import read_checkboxes                   # noqa: E402
import register                          # noqa: E402

# (key, label, description, weight). Weights are the share of wall-clock each stage
# takes; aligning the scan onto the template is nearly all of it.
STAGES = [
    ("align", "Aligning pages",
     "Matching each scanned page onto the blank form", 0.88),
    ("boxes", "Reading tick boxes",
     "Measuring pen ink in every tick box and resolving each question", 0.12),
]
STAGE_KEYS = [s[0] for s in STAGES]


@dataclass
class Job:
    id: str
    filename: str
    pages: list[int]                # the 1-based scan pages this job covers
    total_pages: int
    status: str = "queued"          # queued | running | done | error
    stage: str = "align"
    message: str = "Queued"
    progress: float = 0.0           # 0..1 overall
    stage_progress: float = 0.0     # 0..1 within the current stage
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    error: str | None = None
    result: dict | None = None

    @property
    def stage_index(self) -> int:
        return STAGE_KEYS.index(self.stage) if self.stage in STAGE_KEYS else 0

    def public(self) -> dict:
        now = time.time()
        elapsed = 0.0
        if self.started:
            elapsed = (self.finished or now) - self.started
        d = {
            "job_id": self.id, "filename": self.filename,
            "pages": self.pages, "page_count": len(self.pages),
            "total_pages": self.total_pages,
            "status": self.status, "stage": self.stage,
            "stage_index": self.stage_index, "stage_count": len(STAGES),
            "message": self.message,
            "progress": round(self.progress, 4),
            "stage_progress": round(self.stage_progress, 4),
            "elapsed": round(elapsed, 1),
            "error": self.error,
            "stages": [{"key": k, "label": lab, "description": desc}
                       for k, lab, desc, _ in STAGES],
        }
        if self.status == "done":
            d["result"] = self.result
        return d


class Registry:
    """Thread-safe in-memory job store. Deliberately not a database: jobs are
    per-session work, and the artefacts on disk are the durable record."""

    def __init__(self, keep: int = 40):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._keep = keep

    def add(self, job: Job) -> Job:
        with self._lock:
            self._jobs[job.id] = job
            if len(self._jobs) > self._keep:
                for old in sorted(self._jobs.values(), key=lambda j: j.created)[:-self._keep]:
                    if old.status in ("done", "error"):
                        self._jobs.pop(old.id, None)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)


REGISTRY = Registry()


def _weights() -> dict[str, tuple[float, float]]:
    """stage key -> (offset, weight) so a stage fraction maps onto overall progress."""
    out, acc = {}, 0.0
    for key, _, _, w in STAGES:
        out[key] = (acc, w)
        acc += w
    return out


WEIGHTS = _weights()


def _set(job: Job, stage: str, frac: float, message: str) -> None:
    off, w = WEIGHTS[stage]
    job.stage = stage
    job.stage_progress = max(0.0, min(1.0, frac))
    job.progress = min(0.999, off + w * job.stage_progress)
    job.message = message


def page_count(path: str) -> int:
    with fitz.open(path) as d:
        return len(d)


def run_job(job: Job, pdf_path: str) -> None:
    """Execute the pipeline for one upload. Runs on a worker thread."""
    job.status = "running"
    job.started = time.time()
    doc = job.id
    try:
        pages = list(job.pages)

        _set(job, "align", 0.0, "Aligning pages")
        report = register.run(
            pdf_path, os.path.join(BUILD, "registered", doc),
            identify=True, pages=pages,
            progress=lambda d, t, m: _set(job, "align", d / max(t, 1), m),
        )
        # Alignment renames pages: a scan page is matched to the template page it
        # actually is, so the boxes to read are the TEMPLATE pages that came out of it.
        template_pages = sorted({r["template_page"] for r in report})

        _set(job, "boxes", 0.2, "Measuring ink in every tick box")
        data = read_checkboxes.build(doc, template_pages)
        read_checkboxes.write_outputs(doc, data)
        _set(job, "boxes", 1.0, "Tick boxes read")

        data["source_file"] = job.filename
        data["pages_scanned"] = job.pages

        job.result = data
        job.progress = 1.0
        job.stage_progress = 1.0
        n = sum(1 for c in data["checkboxes"] if c["ticked"])
        job.message = f"{n} tick box{'' if n == 1 else 'es'} marked"
        job.status = "done"
    except Exception as exc:                                  # noqa: BLE001
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        job.message = "Extraction failed"
        traceback.print_exc()
    finally:
        job.finished = time.time()


def parse_pages(spec: str | None, total: int) -> list[int]:
    """Turn a page selection into page numbers. "" or "all" means every page.

    Accepts a list, ranges, or both: "2", "1,3", "2-4", "1,4-6". A bare number is a
    single page, NOT the first N - selecting page 2 must not drag page 1 along with it.
    """
    if spec is None or not str(spec).strip() or str(spec).strip().lower() == "all":
        return list(range(1, total + 1))
    want: set[int] = set()
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part[1:]:                       # "2-4"; the [1:] allows a stray leading -
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"{part!r} is not a page range like 2-4")
            lo, hi = int(a), int(b)
            if lo > hi:
                lo, hi = hi, lo
            want.update(range(lo, hi + 1))
        elif part.isdigit():
            want.add(int(part))
        else:
            raise ValueError(f"{part!r} is not a page number")
    inside = sorted(p for p in want if 1 <= p <= total)
    if not inside:
        raise ValueError(f"none of those pages exist in a {total}-page document")
    return inside


def start(filename: str, data: bytes, pages: str | None) -> Job:
    """Persist the upload, resolve which pages to scan, and launch the job."""
    os.makedirs(UPLOADS, exist_ok=True)
    job_id = uuid.uuid4().hex[:12]
    ext = os.path.splitext(filename)[1].lower() or ".pdf"
    path = os.path.join(UPLOADS, f"{job_id}{ext}")
    with open(path, "wb") as fh:
        fh.write(data)

    total = page_count(path)
    want = parse_pages(pages, total)

    job = REGISTRY.add(Job(id=job_id, filename=filename, pages=want, total_pages=total))
    threading.Thread(target=run_job, args=(job, path), daemon=True,
                     name=f"checkboxes-{job_id}").start()
    return job


def cleanup(job_id: str) -> None:
    """Drop a job's artefacts. Uploads are customer forms, so make removal explicit
    and complete rather than leaving files behind after a review is finished."""
    shutil.rmtree(os.path.join(BUILD, "registered", job_id), ignore_errors=True)
    for f in (os.path.join(BUILD, "output", f"{job_id}.json"),
              os.path.join(BUILD, "output", f"{job_id}.csv")):
        try:
            os.remove(f)
        except OSError:
            pass
    for ext in (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
        try:
            os.remove(os.path.join(UPLOADS, f"{job_id}{ext}"))
        except OSError:
            pass
