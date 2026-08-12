import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import './App.css'

const POLL_MS = 1200
const MAX_PAGES = 9

/* "1, 2, 5" but "2-5" when they run on — a selection reads better collapsed. */
function listPages(ps) {
  if (!ps || !ps.length) return ''
  const runs = []
  for (const p of [...ps].sort((a, b) => a - b)) {
    const last = runs[runs.length - 1]
    if (last && p === last[1] + 1) last[1] = p
    else runs.push([p, p])
  }
  return runs.map(([a, b]) => (a === b ? `${a}` : `${a}–${b}`)).join(', ')
}
const fmtTime = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`

/* The key a checkbox record shares with its question — the same one the backend
   groups on (page + section + wording), so the two views line up without the server
   sending it twice, and a question repeated on another page stays separate. */
const qKey = (r) => `${r.page}|${r.section}|${r.question || r.option}`

/* ============================ results ============================ */

function TickMark({ on }) {
  return (
    <span className={`tick ${on ? 'on' : ''}`} aria-hidden="true">
      {on && (
        <svg viewBox="0 0 24 24" fill="none" strokeWidth="3.5" strokeLinecap="round" strokeLinejoin="round">
          <path d="M5 13l4 4L19 7" />
        </svg>
      )}
    </span>
  )
}

/* One option inside a question: the box as the scanner saw it, what was measured in
   it, and whether that counted as a mark. The crop is the evidence — an ink fraction
   on its own is not something a reviewer can argue with. */
function OptionRow({ jobId, rec }) {
  return (
    <div className={`opt ${rec.ticked ? 'on' : ''} ${rec.needs_review ? 'flagged' : ''}`}>
      <div className="opt-head">
        <TickMark on={rec.ticked} />
        <span className="opt-name">{rec.option || <em>unlabelled box</em>}</span>
        <span className="opt-score" title={`interior ${rec.interior} · halo ${rec.halo}`}>
          {(rec.score * 100).toFixed(1)}% ink
        </span>
        {rec.ticked && rec.confidence === 'low' && <span className="pill low">Check</span>}
      </div>
      {/* why a box with ink visibly near it still reads as empty */}
      {rec.note && <div className="opt-note">{rec.note}</div>}
      <img
        className="opt-crop"
        src={`/api/jobs/${jobId}/boxes/${encodeURIComponent(rec.field)}/crop.png`}
        alt={`Tick box for ${rec.option}`}
        loading="lazy"
        onError={(e) => { e.currentTarget.style.display = 'none' }}
      />
    </div>
  )
}

function QuestionRow({ jobId, q, options }) {
  const [open, setOpen] = useState(false)
  const answered = q.answer.length > 0
  const answer = q.standalone ? 'Ticked' : q.answer.join(', ')

  return (
    <div className={`qrow ${q.needs_review ? 'flagged' : ''} ${answered ? '' : 'blank'} ${open ? 'open' : ''}`}>
      <button className="qrow-main" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className="qrow-q">
          {q.question}
          <span className="qrow-meta">
            page {q.page} · {options.length} box{options.length === 1 ? '' : 'es'}
            {q.select_mode === 'many' ? ' · select all that apply' : ''}
          </span>
        </span>
        <span className="qrow-a">
          {/* An unfilled question is a reading, not a gap: every box was measured and
              none of them held a mark. Saying so is the whole point of listing it. */}
          {answered
            ? <span className="answer">{answer}</span>
            : <span className="answer none">Nothing ticked</span>}
          <span className="qrow-chev" aria-hidden="true" />
        </span>
      </button>
      {q.note && <div className="qrow-note">{q.note}</div>}
      {open && (
        <div className="qrow-opts">
          {options.map((o) => <OptionRow key={o.field} jobId={jobId} rec={o} />)}
        </div>
      )}
    </div>
  )
}

function Section({ jobId, name, questions, byQuestion }) {
  const [open, setOpen] = useState(true)
  const answered = questions.filter((q) => q.answer.length).length
  const flagged = questions.filter((q) => q.needs_review).length

  return (
    <div className="sect">
      <button className="sect-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className={`sect-caret ${open ? 'on' : ''}`} aria-hidden="true" />
        <span className="sect-name">{name}</span>
        <span className="sect-count">{answered} of {questions.length} answered</span>
        {flagged > 0 && <span className="sect-flag">{flagged} to review</span>}
      </button>
      {open && (
        <div className="sect-body">
          {questions.map((q) => (
            <QuestionRow
              key={qKey(q)}
              jobId={jobId}
              q={q}
              options={byQuestion.get(qKey(q)) || []}
            />
          ))}
        </div>
      )}
    </div>
  )
}

function Results({ job, onReset }) {
  const data = job.result
  const jobId = job.job_id
  // Every question is shown by default, including the ones nobody ticked. Hiding them
  // would turn "no box was marked" into "this question does not exist", and those are
  // the two things a reviewer most needs to tell apart.
  const [filter, setFilter] = useState('all')        // all | answered | review

  const { sections, byQuestion, stats } = useMemo(() => {
    const boxes = data.checkboxes || []
    const qs = data.questions || []

    const map = new Map()
    for (const r of boxes) {
      const k = qKey(r)
      if (!map.has(k)) map.set(k, [])
      map.get(k).push(r)
    }

    // The backend hands the questions over in the order they are printed - down each
    // page, then across each row - so grouping in arrival order reproduces the form.
    // Sections are keyed by page as well as name because the form reuses a heading:
    // "For Bank Use Only" opens page 1 and returns on page 9, and merging those two
    // would drop page 9's block into the middle of page 1's.
    const order = []
    const bySection = new Map()
    for (const q of qs) {
      const key = `${q.page}|${q.section || 'Other'}`
      if (!bySection.has(key)) {
        bySection.set(key, { key, page: q.page, name: q.section || 'Other', questions: [] })
        order.push(key)
      }
      bySection.get(key).questions.push(q)
    }

    return {
      byQuestion: map,
      sections: order.map((key) => bySection.get(key)),
      stats: {
        boxes: boxes.length,
        ticked: boxes.filter((b) => b.ticked).length,
        questions: qs.length,
        answered: qs.filter((q) => q.answer.length).length,
        blank: qs.filter((q) => !q.answer.length).length,
        review: qs.filter((q) => q.needs_review).length,
      },
    }
  }, [data])

  const shown = useMemo(() => sections
    .map((s) => ({
      ...s,
      questions: s.questions.filter((q) => (
        filter === 'all' ? true
          : filter === 'review' ? q.needs_review
            : q.answer.length > 0)),
    }))
    .filter((s) => s.questions.length), [sections, filter])

  const badPages = (data.alignment || []).filter((p) => !p.ok)

  return (
    <div className="results">
      <div className={`banner ${stats.review ? 'review' : 'ok'}`}>
        <span className="dot" />
        {stats.review
          ? `${stats.review} question${stats.review === 1 ? '' : 's'} to review`
          : 'Every marked box read cleanly'}
        <span className="note">
          &nbsp;&middot;&nbsp;{stats.ticked} of {stats.boxes} boxes ticked across{' '}
          {Array.isArray(data.pages_scanned)
            ? `page${data.pages_scanned.length === 1 ? '' : 's'} ${listPages(data.pages_scanned)}`
            : `${data.pages_scanned} pages`}
        </span>
      </div>

      {badPages.length > 0 && (
        <div className="banner error">
          <span className="dot" style={{ background: 'var(--red)' }} />
          Alignment problems on page{badPages.length > 1 ? 's' : ''}{' '}
          {badPages.map((p) => p.template_page).join(', ')}
          <span className="note">
            &nbsp;&middot;&nbsp;a page that did not align is measured over the wrong
            rectangles, so its boxes cannot be trusted
          </span>
        </div>
      )}

      <div className="res-bar">
        <div className="stat-row">
          <div className="stat"><b>{stats.boxes}</b><span>boxes read</span></div>
          <div className="stat"><b>{stats.ticked}</b><span>ticked</span></div>
          <div className="stat"><b>{stats.answered}</b><span>of {stats.questions} answered</span></div>
          <div className="stat"><b>{stats.blank}</b><span>nothing ticked</span></div>
          <div className={`stat ${stats.review ? 'warn' : ''}`}><b>{stats.review}</b><span>to review</span></div>
        </div>
        <div className="seg">
          {[['all', 'All questions'], ['answered', 'Answered only'], ['review', 'To review']].map(([k, lab]) => (
            <button key={k} className={`seg-btn ${filter === k ? 'on' : ''}`} onClick={() => setFilter(k)}>
              {lab}
            </button>
          ))}
        </div>
      </div>

      <div className="sections">
        {shown.length === 0
          ? <div className="empty-note">
              {filter === 'review'
                ? 'Nothing flagged — every marked box was unambiguous.'
                : filter === 'answered'
                  ? 'No question on these pages had a box ticked.'
                  : 'No tick boxes on the pages that were scanned.'}
            </div>
          : shown.map((s, i) => (
              <div key={s.key} className="sect-wrap">
                {/* a page marker wherever the form turns over, so the list can be
                    followed against the paper copy without counting sections */}
                {(i === 0 || shown[i - 1].page !== s.page) && (
                  <div className="page-band">
                    <span className="page-band-n">Page {s.page}</span>
                    <span className="page-band-rule" />
                  </div>
                )}
                <Section jobId={jobId} byQuestion={byQuestion} {...s} />
              </div>
            ))}
      </div>

      <div className="result-actions">
        <button className="btn btn-ghost" onClick={() => window.open(`/api/jobs/${jobId}/download.json`, '_blank')}>Download JSON</button>
        <button className="btn btn-ghost" onClick={() => window.open(`/api/jobs/${jobId}/download.csv`, '_blank')}>Download CSV</button>
        <button className="btn btn-primary" onClick={onReset}>Read another form</button>
      </div>
    </div>
  )
}

/* ============================ processing ============================ */

function CheckIcon() {
  return (
    <svg className="ck" viewBox="0 0 24 24" fill="none" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round">
      <path d="M5 13l4 4L19 7" />
    </svg>
  )
}

function Pipeline({ job }) {
  const stages = job.stages || []
  const idx = job.stage_index ?? 0
  return (
    <div className="pipeline-wrap">
      <div className="pl-head"><span className="live" />Reading {job.filename}</div>

      <div className="pl-pages">
        {(job.pages || []).map((p) => (
          <img
            key={p}
            className={`pl-page ${idx > 0 ? 'ready' : ''}`}
            src={`/api/jobs/${job.job_id}/pages/${p}/preview.png?width=320`}
            alt={`Page ${p}`}
            onError={(e) => { e.currentTarget.style.visibility = 'hidden' }}
          />
        ))}
      </div>

      <div className="pipeline">
        {stages.map((s, i) => {
          const state = i < idx ? 'done' : i === idx ? 'active' : 'pending'
          return (
            <div key={s.key} className={`pl-item ${state}`} style={{ animationDelay: `${0.06 * i}s` }}>
              <div className="pl-rail">
                <div className="pl-node">
                  {state === 'done' ? <CheckIcon />
                    : state === 'active' ? <span className="pl-spin" />
                      : <span className="pl-num">{i + 1}</span>}
                </div>
                {i < stages.length - 1 && (
                  <div className="pl-line">
                    <span className="pl-fill" />
                    <span className="pl-flow" />
                  </div>
                )}
              </div>
              <div className="pl-body">
                <div className="pl-title">{s.label}</div>
                <div className="pl-status">
                  {state === 'done' ? 'Completed' : state === 'active' ? 'In progress' : 'Pending'}
                </div>
                <div className="pl-desc">{state === 'active' ? job.message : s.description}</div>
              </div>
            </div>
          )
        })}
      </div>

      <div className="proc-track">
        <div className="proc-bar" style={{ width: `${Math.max(2, job.progress * 100)}%` }} />
      </div>
      <div className="proc-time">
        {Math.round(job.progress * 100)}% &middot; {fmtTime(job.elapsed || 0)} elapsed &middot; running locally
      </div>
    </div>
  )
}

/* Types out a heading segment-by-segment with a blinking caret. */
function Typewriter({ segments, speed = 46, startDelay = 350 }) {
  const total = segments.reduce((a, s) => a + (s.text ? s.text.length : 0), 0)
  const [n, setN] = useState(0)
  useEffect(() => {
    let i = 0
    let timer
    const start = setTimeout(function tick() {
      i += 1
      setN(i)
      if (i < total) timer = setTimeout(tick, speed)
    }, startDelay)
    return () => { clearTimeout(start); clearTimeout(timer) }
  }, [total, speed, startDelay])

  let used = 0
  const done = n >= total
  return (
    <>
      {segments.map((s, idx) => {
        if (s.br) return n >= used ? <br key={idx} /> : null
        const take = Math.max(0, Math.min(s.text.length, n - used))
        used += s.text.length
        return <span key={idx} className={s.className || ''}>{s.text.slice(0, take)}</span>
      })}
      <span className={`caret ${done ? 'done' : ''}`}>&nbsp;</span>
    </>
  )
}

/* ============================ app ============================ */

export default function App() {
  const [file, setFile] = useState(null)
  const [pageCount, setPageCount] = useState(null)
  const [pages, setPages] = useState([1])
  const [job, setJob] = useState(null)
  const [status, setStatus] = useState('idle')   // idle | processing | done | error
  const [error, setError] = useState(null)
  const [health, setHealth] = useState(null)
  const [drag, setDrag] = useState(false)
  const inputRef = useRef(null)
  const workRef = useRef(null)
  const resultsRef = useRef(null)

  useEffect(() => {
    fetch('/api/health').then((r) => r.json()).then(setHealth).catch(() => setHealth(null))
  }, [])

  const pickFile = useCallback(async (f) => {
    if (!f) return
    setFile(f)
    setJob(null)
    setStatus('idle')
    setError(null)
    setPages([1])
    setPageCount(null)
    // Read the page count in the browser so the page selector knows its range
    // before anything is uploaded.
    if (f.type === 'application/pdf' || /\.pdf$/i.test(f.name)) {
      try {
        const buf = await f.arrayBuffer()
        const text = new TextDecoder('latin1').decode(buf)
        const m = text.match(/\/Type\s*\/Page[^s]/g)
        setPageCount(m ? m.length : null)
      } catch { setPageCount(null) }
    } else {
      setPageCount(1)
    }
  }, [])

  const onDrop = useCallback((e) => {
    e.preventDefault()
    setDrag(false)
    const f = e.dataTransfer.files?.[0]
    if (f) pickFile(f)
  }, [pickFile])

  // Poll the job while it runs.
  useEffect(() => {
    if (status !== 'processing' || !job?.job_id) return
    let alive = true
    const tick = async () => {
      try {
        const res = await fetch(`/api/jobs/${job.job_id}`)
        if (!res.ok) throw new Error(`Server error (${res.status})`)
        const j = await res.json()
        if (!alive) return
        setJob(j)
        if (j.status === 'done') setStatus('done')
        else if (j.status === 'error') { setError(j.error || 'Extraction failed'); setStatus('error') }
      } catch (err) {
        if (alive) { setError(err.message); setStatus('error') }
      }
    }
    const t = setInterval(tick, POLL_MS)
    tick()
    return () => { alive = false; clearInterval(t) }
  }, [status, job?.job_id])

  useEffect(() => {
    if (status === 'processing') {
      requestAnimationFrame(() => workRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }))
    } else if (status === 'done') {
      const t = setTimeout(() => resultsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120)
      return () => clearTimeout(t)
    }
  }, [status])

  const extract = useCallback(async () => {
    if (!file) return
    setStatus('processing')
    setError(null)
    try {
      const form = new FormData()
      form.append('file', file)
      // a selection, not a count: '2' means page 2 alone
      form.append('pages', pages.join(','))
      const res = await fetch('/api/extract', { method: 'POST', body: form })
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}))
        throw new Error(detail.detail || `Server error (${res.status})`)
      }
      setJob(await res.json())
    } catch (err) {
      setError(err.message || 'Could not read the form')
      setStatus('error')
    }
  }, [file, pages])

  const reset = useCallback(() => {
    setFile(null)
    setJob(null)
    setStatus('idle')
    setError(null)
    setPageCount(null)
    setPages([1])
  }, [])

  const maxPages = Math.min(pageCount || MAX_PAGES, MAX_PAGES)
  const togglePage = (n) => setPages((prev) => prev.includes(n)
    ? prev.filter((p) => p !== n)
    : [...prev, n].sort((a, b) => a - b))
  const schemaDown = health && !health.schema_ready

  return (
    <div className="app">
      <nav className="nav">
        <div className="nav-inner">
          <div className="nav-logo">
            <span className="logo-badge">HBL</span>
            <span className="logo-ring" />
          </div>
          <div className="nav-lockup">
            <span className="nav-title">Checkbox Reader</span>
            <span className="nav-desc">Account Opening &middot; Customer Information</span>
          </div>
          <div className="nav-right">
            <span className="nav-chip"><span className="live" />On-premise</span>
            <span className="nav-chip"><span className="lock-dot" />No model</span>
          </div>
        </div>
        <span className="nav-accent" />
      </nav>

      <div className="container">
        <section className="hero">
          <div className="eyebrow">Intelligent Document Processing</div>
          <h1 className="hero-title">
            <Typewriter
              segments={[
                { text: 'Every ticked box,' },
                { br: true },
                { text: 'read by measurement', className: 'accent' },
              ]}
            />
          </h1>
          <p>
            Upload a scanned Customer Information Form. Each page is aligned onto the blank
            template, and every tick box is read by measuring the pen ink inside it &mdash;
            no OCR, no vision model, nothing leaves this machine. Tick boxes only: no other
            field is extracted.
          </p>
          <div className="steps">
            <div className="step"><span className="step-n">1</span>Upload form</div>
            <span className="step-sep">&middot;</span>
            <div className="step"><span className="step-n">2</span>Choose pages</div>
            <span className="step-sep">&middot;</span>
            <div className="step"><span className="step-n">3</span>Review &amp; export</div>
          </div>
          {!file && (
            <div className="hero-actions">
              <button className="btn btn-primary" onClick={() => inputRef.current?.click()}>
                Upload a form
              </button>
              <span className="hero-note"><span className="live" />No data leaves this machine</span>
            </div>
          )}
          {health?.schema_ready && (
            <div className="hero-facts">
              <span><b>{health.checkbox_count}</b> tick boxes mapped</span>
              <span><b>{health.question_count}</b> questions</span>
              <span><b>{health.template_pages}</b> template pages</span>
            </div>
          )}
        </section>

        <main className="section" ref={workRef}>
          {schemaDown && status === 'idle' && (
            <div className="banner error alert-wide">
              <span className="dot" style={{ background: 'var(--red)' }} />
              The tick box schema has not been built
              <span className="note">
                &nbsp;&middot;&nbsp;run <code>python src/build_schema.py</code> once, then reload
              </span>
            </div>
          )}

          {!file && (
            <div
              className={`dropzone ${drag ? 'drag' : ''}`}
              onClick={() => inputRef.current?.click()}
              onDragOver={(e) => { e.preventDefault(); setDrag(true) }}
              onDragLeave={() => setDrag(false)}
              onDrop={onDrop}
            >
              <div className="dz-icon">
                <svg viewBox="0 0 24 24" fill="none" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M12 16V4M12 4l-4 4M12 4l4 4" />
                  <path d="M4 16v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2" />
                </svg>
              </div>
              <div className="dz-title">Drop a scanned form here, or click to browse</div>
              <div className="dz-sub">PDF (up to 9 pages) or a single page image &middot; PNG, JPG, TIFF</div>
              <input
                ref={inputRef}
                type="file"
                accept="application/pdf,image/png,image/jpeg,image/webp,image/bmp,image/tiff"
                hidden
                onChange={(e) => pickFile(e.target.files?.[0])}
              />
            </div>
          )}

          {file && status === 'idle' && (
            <div className="setup">
              <div className="card">
                <div className="card-title">Document</div>
                <div className="file-line">
                  <span className="file-ico" aria-hidden="true" />
                  <span className="file-name">{file.name}</span>
                  <span className="file-meta">
                    {(file.size / 1024 / 1024).toFixed(1)} MB
                    {pageCount ? ` · ${pageCount} page${pageCount === 1 ? '' : 's'}` : ''}
                  </span>
                </div>
              </div>

              <div className="card">
                <div className="card-title">Pages to read</div>
                <p className="card-sub">
                  Pick any pages you like &mdash; they need not start at page 1, and page 2
                  on its own is a valid choice. Only pages 1, 2, 3, 5 and 9 of this form
                  carry tick boxes.
                </p>
                <div className="page-picker">
                  {Array.from({ length: maxPages }, (_, i) => i + 1).map((n) => (
                    <button
                      key={n}
                      className={`page-chip ${pages.includes(n) ? 'on' : ''}`}
                      onClick={() => togglePage(n)}
                      title={pages.includes(n) ? `Skip page ${n}` : `Also read page ${n}`}
                    >
                      {n}
                    </button>
                  ))}
                  {maxPages > 1 && (
                    <button
                      className={`page-chip all ${pages.length === maxPages ? 'on' : ''}`}
                      onClick={() => setPages(pages.length === maxPages
                        ? [1]
                        : Array.from({ length: maxPages }, (_, i) => i + 1))}
                    >
                      {pages.length === maxPages ? 'Clear' : `All ${maxPages}`}
                    </button>
                  )}
                </div>
                <div className="page-summary">
                  {pages.length === 0
                    ? 'Select at least one page'
                    : `Reading ${pages.length === 1 ? 'page' : 'pages'} ${listPages(pages)} of ${pageCount || '?'}`}
                </div>
              </div>

              <div className="preview-actions">
                <button className="btn btn-ghost" onClick={reset}>Choose another</button>
                <button className="btn btn-primary" onClick={extract}
                        disabled={pages.length === 0}>Read tick boxes</button>
              </div>
              <p className="hint">Runs locally &middot; a few seconds per page</p>
            </div>
          )}

          {status === 'processing' && job && <Pipeline job={job} />}

          {status === 'error' && (
            <div className="setup">
              <div className="banner error">
                <span className="dot" style={{ background: 'var(--red)' }} />{error}
              </div>
              <div className="preview-actions">
                <button className="btn btn-ghost" onClick={reset}>Start over</button>
                <button className="btn btn-primary" onClick={extract}>Try again</button>
              </div>
            </div>
          )}

          {status === 'done' && job?.result && (
            <div ref={resultsRef}>
              <Results job={job} onReset={reset} />
            </div>
          )}
        </main>
      </div>

      <footer className="footer">
        <div className="footer-inner">
          <div><span className="brand">HBL</span>&nbsp;&nbsp;Account Opening Form &middot; Checkbox Extraction</div>
          <div className="fnote">Read by measuring ink &middot; no data leaves this machine</div>
        </div>
      </footer>
    </div>
  )
}
