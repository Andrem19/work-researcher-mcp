"""Local mock ATS for browser upload / iframe / popup / multi-step tests.

Runs only on 127.0.0.1 with an ephemeral port. No external network, no real
accounts, no credentials; submissions are stored in memory for assertions.
"""
from __future__ import annotations

import hashlib
import html
import json
import threading
import time
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def _page(title: str, body: str) -> bytes:
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title></head>"
        f"<body>{body}</body></html>"
    ).encode("utf-8")


SIMPLE_FORM = """
<h1>Employer ATS — Simple application</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="simple">
  <input name="full_name" aria-label="Full name" placeholder="Full name">
  <input name="email" aria-label="Email" placeholder="Email">
  <input type="file" name="cv_file" aria-label="CV file" accept=".docx,.pdf,.txt">
  <button type="submit" aria-label="Submit application">Submit application</button>
</form>
"""

DYNAMIC_FORM = """
<h1>Employer ATS — Dynamic upload</h1>
<form id="dynform" action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="dynamic">
  <input id="dyn_name" name="full_name" aria-label="Full name" placeholder="Full name">
  <input id="dyn_email" name="email" aria-label="Email" placeholder="Email">
  <input type="file" id="dynamic_file" name="cv_file" accept=".docx,.pdf,.txt"
         aria-label="Dynamic CV input" style="display:none">
  <button type="button" id="choose_btn" aria-label="Choose CV">Choose CV</button>
  <div id="preview">No file selected</div>
  <button type="button" id="next_btn" aria-label="Next" disabled>Next</button>
</form>
<script>
const dyFile = document.getElementById('dynamic_file');
const dyPreview = document.getElementById('preview');
const dyNext = document.getElementById('next_btn');
document.getElementById('choose_btn').addEventListener('click', () => dyFile.click());
dyFile.addEventListener('change', () => {
  dyPreview.textContent = 'Uploading...';
  setTimeout(() => {
    const f = dyFile.files && dyFile.files[0];
    dyPreview.textContent = f ? ('Selected: ' + f.name) : 'No file selected';
    dyNext.disabled = !f;
  }, 350);
});
dyNext.addEventListener('click', () => {
  if (!dyFile.files || !dyFile.files.length) return;
  document.getElementById('dynform').submit();
});
</script>
"""

FRAME_FORM = """
<h1>Employer ATS — Iframe form</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="iframe">
  <input name="full_name" aria-label="Iframe full name" placeholder="Full name">
  <input name="email" aria-label="Iframe email" placeholder="Email">
  <input type="file" name="cv_file" aria-label="Iframe CV file" accept=".docx,.pdf,.txt">
  <button type="submit" aria-label="Iframe submit application">Submit application</button>
</form>
"""

IFRAME_PAGE = """
<h1>Employer ATS — Iframe portal</h1>
<iframe id="ats_frame" name="ats_frame" src="/frame-form" width="720" height="420"></iframe>
"""

POPUP_PAGE = """
<h1>Employer ATS — Popup portal</h1>
<button type="button" id="open_form" aria-label="Open application form"
        onclick="window.open('/popup-form', 'ats_popup', 'width=900,height=700')">Open application form</button>
<div id="popup_note">A new window will open</div>
"""

STALE_PAGE = """
<h1>Employer ATS — Stale reference page</h1>
<div id="holder">
  <form id="staleform" action="/submit" method="post" enctype="multipart/form-data">
    <input type="hidden" name="flow" value="stale">
    <div id="fields">
      <input id="a" name="full_name" aria-label="Full name" placeholder="Full name">
      <input id="b" name="email" aria-label="Email" placeholder="Email">
    </div>
    <button type="button" id="shuffle" aria-label="Shuffle layout">Shuffle layout</button>
    <button type="submit" aria-label="Submit application">Submit application</button>
  </form>
</div>
<div id="status"></div>
<script>
let flipped = false;
document.getElementById('shuffle').addEventListener('click', () => {
  const oldFields = document.getElementById('fields');
  const wrap = document.createElement('div');
  wrap.id = 'fields';
  const na = document.createElement('input');
  na.id = 'a'; na.name = 'full_name'; na.setAttribute('aria-label', 'Full name');
  na.setAttribute('placeholder', 'Full name');
  const nb = document.createElement('input');
  nb.id = 'b'; nb.name = 'email'; nb.setAttribute('aria-label', 'Email');
  nb.setAttribute('placeholder', 'Email');
  if (!flipped) { wrap.appendChild(nb); wrap.appendChild(na); flipped = true; }
  else { wrap.appendChild(na); wrap.appendChild(nb); flipped = false; }
  oldFields.replaceWith(wrap);
  document.getElementById('status').textContent = 'Layout updated';
});
</script>
"""

MULTI_FORM = """
<h1>Employer ATS — Multi-step form</h1>
<form id="multiform" action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="multi">
  <div id="step1">
    <h2>Step 1 — Personal details</h2>
    <input id="m_name" name="full_name" aria-label="Full name" placeholder="Full name">
    <input id="m_email" name="email" type="email" aria-label="Email" placeholder="Email">
    <div id="err1" class="error"></div>
    <button type="button" id="next1" aria-label="Next from personal details">Next</button>
  </div>
  <div id="step2" style="display:none">
    <h2>Step 2 — CV and salary</h2>
    <input type="file" id="m_cv" name="cv_file" accept=".docx,.pdf" aria-label="CV file for multi-step">
    <div id="preview2">No file selected</div>
    <input id="m_salary" name="salary" aria-label="Salary expectation" placeholder="Salary expectation">
    <div id="err2" class="error"></div>
    <button type="button" id="next2" aria-label="Next from CV step">Next</button>
  </div>
  <div id="step3" style="display:none">
    <h2>Step 3 — Review and submit</h2>
    <div id="review">Review pending</div>
    <button type="submit" id="submit_multi" aria-label="Submit multi-step application">Submit application</button>
  </div>
</form>
<script>
const mName = document.getElementById('m_name');
const mEmail = document.getElementById('m_email');
const mCv = document.getElementById('m_cv');
const mSalary = document.getElementById('m_salary');
const err1 = document.getElementById('err1');
const err2 = document.getElementById('err2');
const preview2 = document.getElementById('preview2');
const step1 = document.getElementById('step1');
const step2 = document.getElementById('step2');
const step3 = document.getElementById('step3');
function fileError(name) {
  if (!name) return 'Please attach your CV as DOCX or PDF';
  if (!/\\.(docx|pdf)$/i.test(name)) return 'Unsupported file type: ' + name;
  return '';
}
document.getElementById('next1').addEventListener('click', () => {
  err1.textContent = '';
  if (!mName.value.trim()) { setTimeout(() => { err1.textContent = 'Please enter your full name'; }, 200); return; }
  if (!mEmail.value.trim()) { setTimeout(() => { err1.textContent = 'Please enter your email'; }, 200); return; }
  step1.style.display = 'none';
  step2.style.display = 'block';
});
mCv.addEventListener('change', () => {
  const name = (mCv.files && mCv.files[0]) ? mCv.files[0].name : '';
  err2.textContent = '';
  preview2.textContent = name ? ('Selected: ' + name) : 'No file selected';
  setTimeout(() => { err2.textContent = fileError(name); }, 250);
});
document.getElementById('next2').addEventListener('click', () => {
  const name = (mCv.files && mCv.files[0]) ? mCv.files[0].name : '';
  const fe = fileError(name);
  err2.textContent = fe;
  if (fe) return;
  step2.style.display = 'none';
  step3.style.display = 'block';
  document.getElementById('review').innerText =
    'Full name: ' + mName.value + ' | Email: ' + mEmail.value +
    ' | Salary: ' + mSalary.value + ' | CV: ' + name;
});
</script>
"""

JOBS_JSONLD_PAGE = """
<h1>Search results</h1>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "JobPosting",
  "title": "Graduate Engineering Geologist",
  "identifier": {"@type": "PropertyValue", "value": "88664422"},
  "url": "https://uk.indeed.com/viewjob?jk=aaaa1111bbbb2222",
  "hiringOrganization": {"@type": "Organization", "name": "North Geo Ltd"},
  "jobLocation": {"@type": "Place", "address": {"addressLocality": "Blackpool", "addressRegion": "Lancashire", "addressCountry": "GB"}},
  "baseSalary": {"@type": "MonetaryAmount", "currency": "GBP", "value": {"@type": "QuantitativeValue", "minValue": 36000, "maxValue": 40000, "unitText": "YEAR"}},
  "jobLocationType": "TELECOMMUTE",
  "description": "<p>Entry level ground investigation role with borehole logging and hybrid site visits.</p>",
  "datePosted": "2026-12-20"
}
</script>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@graph": [{
    "@type": "JobPosting",
    "title": "Field Geologist",
    "identifier": "GD-778",
    "url": "https://www.glassdoor.co.uk/job-listing/geologist-778",
    "hiringOrganization": "Field Geo Ltd",
    "jobLocation": {"addressLocality": "Preston", "addressCountry": "GB"},
    "baseSalary": {"currency": "GBP", "value": {"value": 35000, "unitText": "YEAR"}},
    "description": "Hybrid field geology role with nationwide travel and paid expenses."
  }]
}
</script>
"""

JOBS_CARDS_PAGE = """
<h1>Job cards</h1>
<nav><a href="/">Home</a></nav>
<main>
  <article class="job-card" data-job-id="CARD-1001">
    <h2><a href="https://uk.indeed.com/viewjob?jk=1111222233334444">Graduate Geologist</a></h2>
    <span class="company">Rock Labs Ltd</span>
    <span class="location">Blackpool</span>
    <span class="salary">£34,000 per year</span>
    <p>Hybrid graduate ground investigation role with logging and reporting.</p>
  </article>
  <article class="job-card" data-job-id="CARD-1002">
    <h2><a href="https://www.reed.co.uk/jobs/field-geologist/57712345">Field Geologist</a></h2>
    <span class="company">Field Geo Ltd</span>
    <span class="location">Lancaster</span>
    <span class="salary">£36,500 - £40,000 per year</span>
    <p>Field based role with nationwide travel and paid overnight stays.</p>
  </article>
</main>
"""

JOBS_EMPTY_PAGE = """
<h1>No matching jobs</h1>
<p>Try broader keywords or another location.</p>
<a href="/">Back home</a>
"""

SMART_APPLY_PAGE = """
<h1>Employer Smart Apply</h1>
<label>Upload CV <input type="file" id="smart_cv" name="cv_file" accept=".docx,.pdf" aria-label="Upload CV"></label>
<div id="preview" class="preview">Old_CV_Data_Analytics.pdf</div>
<div id="status" role="status">Idle</div>
<div id="error" role="alert"></div>
<script>
const params = new URLSearchParams(location.search);
const mode = params.get('mode') || 'ok';
const delay = parseInt(params.get('delay') || '350', 10);
const input = document.getElementById('smart_cv');
const preview = document.getElementById('preview');
const status = document.getElementById('status');
const error = document.getElementById('error');
if (mode === 'old') { preview.textContent = 'Candidate_CV_Engineering_Geology.pdf'; status.textContent = 'Ready'; }
window.__uploadCount = 0;
input.addEventListener('change', () => {
  const f = input.files && input.files[0];
  if (!f) return;
  window.__uploadCount += 1;
  const name = f.name;
  error.textContent = '';
  if (mode === 'reject') {
    input.value = '';
    status.textContent = 'Failed';
    error.textContent = 'Upload failed: unsupported file';
    return;
  }
  if (!/\\.(docx|pdf)$/i.test(name)) {
    input.value = '';
    status.textContent = 'Failed';
    error.textContent = 'Upload failed: unsupported file';
    return;
  }
  input.value = '';
  if (mode === 'old') return;
  status.textContent = 'Processing: converting ' + name + '...';
  preview.textContent = 'Processing...';
  setTimeout(() => {
    if (mode === 'foreign') {
      status.textContent = 'Ready';
      preview.textContent = 'Existing_CV_Other.pdf';
    } else if (mode === 'extension') {
      status.textContent = 'Ready';
      preview.textContent = name.replace(/\\.docx$/i, '.txt');
    } else {
      const pdf = name.replace(/\\.docx$/i, '.pdf');
      status.textContent = 'Ready';
      preview.textContent = pdf;
    }
  }, delay);
});
</script>
"""


NO_UPLOAD_PAGE = """
<h1>Employer ATS — Manual only portal</h1>
<input name="full_name" aria-label="Full name" placeholder="Full name">
<button type="button" aria-label="Attach CV manually"
        onclick="document.getElementById('note').textContent='Please use the manual portal'">Attach CV manually</button>
<div id="note"></div>
"""


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, dict]]:
    raw = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    )
    msg = BytesParser(policy=default).parsebytes(raw)
    fields: dict[str, str] = {}
    files: dict[str, dict] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[str(name)] = {
                "filename": filename,
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        elif name:
            fields[str(name)] = payload.decode("utf-8", "replace")
    return fields, files


class Handler(BaseHTTPRequestHandler):
    server_version = "MockATS/1.0"

    def log_message(self, fmt, *args):  # silence test server logs
        return

    def _send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        state = self.server.ats_state  # type: ignore[attr-defined]
        if path == "/simple":
            self._send(200, _page("Simple ATS", SIMPLE_FORM))
        elif path == "/jobs-jsonld":
            self._send(200, _page("JSON-LD jobs", JOBS_JSONLD_PAGE))
        elif path == "/jobs-cards":
            self._send(200, _page("Job cards", JOBS_CARDS_PAGE))
        elif path == "/jobs-empty":
            self._send(200, _page("No jobs", JOBS_EMPTY_PAGE))
        elif path == "/smart-apply":
            self._send(200, _page("Smart Apply", SMART_APPLY_PAGE))
        elif path == "/dynamic":
            self._send(200, _page("Dynamic ATS", DYNAMIC_FORM))
        elif path == "/iframe":
            self._send(200, _page("Iframe ATS", IFRAME_PAGE))
        elif path == "/frame-form":
            self._send(200, _page("Iframe form", FRAME_FORM))
        elif path == "/popup":
            self._send(200, _page("Popup ATS", POPUP_PAGE))
        elif path == "/popup-form":
            self._send(200, _page("Popup form", SIMPLE_FORM))
        elif path == "/stale":
            self._send(200, _page("Stale ATS", STALE_PAGE))
        elif path == "/multi":
            self._send(200, _page("Multi-step ATS", MULTI_FORM))
        elif path == "/no-upload":
            self._send(200, _page("Manual-only ATS", NO_UPLOAD_PAGE))
        elif path == "/state":
            body = json.dumps({"submissions": state["submissions"]}).encode("utf-8")
            self._send(200, body, "application/json")
        else:
            self._send(404, _page("Not found", "<h1>Not found</h1>"))

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/submit":
            self._send(404, _page("Not found", "<h1>Not found</h1>"))
            return
        state = self.server.ats_state  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        fields: dict[str, str] = {}
        files: dict[str, dict] = {}
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" in ctype:
            fields, files = _parse_multipart(ctype, body)
        else:
            q = parse_qs(body.decode("utf-8", "replace"))
            fields = {k: v[0] for k, v in q.items()}
        time.sleep(0.15)  # realistic small server delay for targeted waits
        entry = {
            "path": self.path,
            "fields": fields,
            "files": files,
            "received_at": time.time(),
        }
        state["submissions"].append(entry)
        summary = (
            "Application complete — "
            f"flow: {html.escape(fields.get('flow', ''))}; "
            f"full_name: {html.escape(fields.get('full_name', ''))}; "
            f"email: {html.escape(fields.get('email', ''))}; "
            f"salary: {html.escape(fields.get('salary', ''))}; "
            f"files: {html.escape(json.dumps(files, ensure_ascii=False))}"
        )
        body_html = (
            "<h1>Application complete</h1>"
            f"<div id='summary'>{summary}</div>"
            "<div id='confirmation'>Thank you. Your application has been received.</div>"
        )
        self._send(200, _page("Application complete", body_html))


class MockATS:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.state = {"submissions": []}
        self.httpd.ats_state = self.state  # type: ignore[attr-defined]
        self.host, self.port = self.httpd.server_address[:2]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def start_mock_ats() -> MockATS:
    return MockATS()


if __name__ == "__main__":
    srv = start_mock_ats()
    print(srv.base_url)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.close()
