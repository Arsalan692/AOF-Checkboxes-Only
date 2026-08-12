"""
FastAPI service for the Account Opening Form checkbox reader.

Endpoints
  POST   /api/extract                              upload a form, start a job
  GET    /api/jobs                                 jobs in this session
  GET    /api/jobs/{id}                            progress, then the result
  GET    /api/jobs/{id}/pages/{n}/preview.png      the aligned page
  GET    /api/jobs/{id}/boxes/{fid}/crop.png       the tick box a reading came from
  GET    /api/jobs/{id}/download.{json,csv}        the assembled output
  DELETE /api/jobs/{id}                            remove the upload and its artefacts
  GET    /api/health                               schema readiness

Nothing here talks to a model or to the network: a tick box is read by measuring ink,
so the whole service is local arithmetic over images.

If the frontend has been built (frontend/dist), it is served from / so that running the
backend alone gives a working page.
"""
from __future__ import annotations

import json
import os

import cv2
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from jobs import BUILD, REGISTRY, ROOT, STAGES, cleanup, start

DIST = os.path.join(ROOT, "frontend", "dist")
SCHEMA = os.path.join(BUILD, "checkbox_schema.json")

MAX_UPLOAD = 64 * 1024 * 1024
ALLOWED = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

DPI = 300
S = DPI / 72.0
# Margins around a tick box when cropping it for review, in PDF points. The right-hand
# margin is wide on purpose: on its own a 11pt square says nothing, and what a reviewer
# needs to see is the box together with the option printed beside it.
CROP_PAD = (10.0, 7.0, 168.0, 7.0)      # left, top, right, bottom

app = FastAPI(title="HBL Account Opening Form - Checkbox Extraction", version="2.0")

# Vite dev server runs on another port; in production the app is same-origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"], allow_headers=["*"],
)


# ------------------------------------------------------------------- helpers
def _job_or_404(job_id: str):
    job = REGISTRY.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown job")
    return job


def _png(img) -> Response:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise HTTPException(500, "Could not encode image")
    return Response(buf.tobytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600"})


_schema_cache: tuple[float, dict] | None = None


def schema_boxes() -> dict:
    """The tick box schema, keyed by field id. Reloaded if the file changes, so
    rebuilding it does not need a server restart."""
    global _schema_cache
    if not os.path.exists(SCHEMA):
        return {}
    stamp = os.path.getmtime(SCHEMA)
    if _schema_cache is None or _schema_cache[0] != stamp:
        with open(SCHEMA, encoding="utf-8") as fh:
            data = json.load(fh)
        _schema_cache = (stamp, {b["id"]: b for b in data.get("checkboxes", [])})
    return _schema_cache[1]


# -------------------------------------------------------------------- routes
@app.get("/api/health")
def health():
    """Everything the UI needs to know before accepting an upload.

    There is only one prerequisite: the checkbox schema harvested from the blank
    template. No model has to be running, because no model is involved.
    """
    boxes = schema_boxes()
    questions = {f"{b['page']}|{b['group'] or b['id']}"
                 for b in boxes.values() if not b["mirror"]}
    return {
        "ok": bool(boxes),
        "schema_ready": bool(boxes),
        "checkbox_count": sum(1 for b in boxes.values() if not b["mirror"]),
        "question_count": len(questions),
        "template_pages": max((b["page"] for b in boxes.values()), default=0),
        "stages": [{"key": k, "label": lab, "description": d} for k, lab, d, _ in STAGES],
    }


@app.post("/api/extract")
async def extract(file: UploadFile = File(...), pages: str | None = Form(None)):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED:
        raise HTTPException(400, f"Unsupported file type {ext or '(none)'}. "
                                 f"Upload a PDF or an image.")
    data = await file.read()
    if not data:
        raise HTTPException(400, "The uploaded file is empty")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File is larger than 64 MB")
    if not schema_boxes():
        raise HTTPException(503, "Checkbox schema missing - run src/build_schema.py first")

    # `pages` is a selection, not a count: "2" reads page 2 on its own, and "1,4-6" reads
    # exactly those. Validation happens inside start(), which knows the document length.
    try:
        job = start(file.filename or "form.pdf", data, pages)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:                                  # noqa: BLE001
        raise HTTPException(400, f"Could not read the document: {exc}") from None
    return JSONResponse(job.public(), status_code=202)


@app.get("/api/jobs")
def list_jobs():
    return {"jobs": [{k: v for k, v in j.public().items() if k != "result"}
                     for j in REGISTRY.all()]}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    return _job_or_404(job_id).public()


@app.delete("/api/jobs/{job_id}")
def job_delete(job_id: str):
    job = _job_or_404(job_id)
    if job.status == "running":
        raise HTTPException(409, "Job is still running")
    cleanup(job_id)
    return {"deleted": job_id}


@app.get("/api/jobs/{job_id}/pages/{page}/preview.png")
def page_preview(job_id: str, page: int, width: int = 1100):
    """The aligned page as the pipeline saw it."""
    _job_or_404(job_id)
    path = os.path.join(BUILD, "registered", job_id, f"reg_p{page}.png")
    if not os.path.exists(path):
        raise HTTPException(404, "No such page for this job")
    img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise HTTPException(500, "Could not read the page image")
    if 200 <= width < img.shape[1]:
        f = width / img.shape[1]
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    return _png(img)


@app.get("/api/jobs/{job_id}/boxes/{field_id}/crop.png")
def box_crop(job_id: str, field_id: str, scale: float = 1.0):
    """The tick box a reading came from, with the option printed beside it.

    This is the review feature that matters: the answer to "is that really ticked?" is
    a picture of the box, and the reviewer should not have to find it on the page.
    Cut live from the aligned page rather than saved per box - the rectangle is known
    exactly, so there is nothing to store.
    """
    _job_or_404(job_id)
    box = schema_boxes().get(field_id)
    if box is None:
        raise HTTPException(404, "Unknown tick box")
    path = os.path.join(BUILD, "registered", job_id, f"reg_p{box['page']}.png")
    if not os.path.exists(path):
        raise HTTPException(404, "That page was not scanned for this job")
    img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise HTTPException(500, "Could not read the page image")

    left, top, right, bottom = CROP_PAD
    x0, y0, x1, y1 = box["rect"]
    h, w = img.shape
    px0 = max(0, int((x0 - left) * S))
    py0 = max(0, int((y0 - top) * S))
    px1 = min(w, int((x1 + right) * S))
    py1 = min(h, int((y1 + bottom) * S))
    if px1 <= px0 or py1 <= py0:
        raise HTTPException(500, "Tick box falls outside the page")
    patch = img[py0:py1, px0:px1]
    if scale and scale != 1.0 and 0.2 <= scale <= 4.0:
        patch = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return _png(patch)


@app.get("/api/jobs/{job_id}/download.{fmt}")
def download(job_id: str, fmt: str):
    job = _job_or_404(job_id)
    if fmt not in ("json", "csv"):
        raise HTTPException(400, "Format must be json or csv")
    if job.status != "done":
        raise HTTPException(409, "Extraction has not finished")
    path = os.path.join(BUILD, "output", f"{job_id}.{fmt}")
    if not os.path.exists(path):
        raise HTTPException(404, "Output file missing")
    base = os.path.splitext(job.filename)[0] or "checkboxes"
    return FileResponse(path, filename=f"{base}-checkboxes.{fmt}",
                        media_type="application/json" if fmt == "json" else "text/csv")


# ------------------------------------------------- serve the built frontend
if os.path.isdir(DIST):
    app.mount("/", StaticFiles(directory=DIST, html=True), name="frontend")
else:
    @app.get("/")
    def no_ui():
        return {
            "message": "API is running. The frontend has not been built.",
            "hint": "Either build it once (cd frontend && npm install && npm run build) "
                    "and restart this server, or run `npm run dev` in frontend/ and "
                    "use http://localhost:5173 - Vite proxies /api here.",
            "api": "/docs",
        }
