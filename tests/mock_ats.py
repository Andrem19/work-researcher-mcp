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

MULTI_BOARD_PAGE = """
<h1>Multi-board search</h1>
<nav>
  <a href="https://www.linkedin.com/jobs/search/?keywords=geologist">Search LinkedIn jobs</a>
  <a href="https://www.rigzone.com/oil/jobs/">Oil jobs home</a>
  <a href="https://careers.example.com/">Careers home</a>
  <a href="https://www.reed.co.uk/jobs/geologist-jobs">Geologist jobs</a>
</nav>
<main>
  <article class="job-card" data-job-id="LI-7001" data-work-mode="remote" data-contract-type="full_time">
    <h2><a href="https://www.linkedin.com/jobs/view/4123456789">Geoscience Data Engineer</a></h2>
    <span class="company">Subsurface Analytics Ltd</span>
    <span class="location">United Kingdom</span>
    <span class="salary">$120,000 per year</span>
    <span class="posted"><time datetime="2026-12-19">19 Dec 2026</time></span>
    <p>Remote geoscience data platform role combining geology and software.</p>
  </article>
  <article class="job-result">
    <h2><a href="https://www.rigzone.com/oil/jobs/postings/1297896_Offshore_Geologist/">Offshore Geologist</a></h2>
    <span class="employer">Gulf Survey Services</span>
    <span class="location">Aberdeen</span>
    <span class="pay">$650 per day</span>
    <p data-work-mode="offshore">Offshore rotational geologist role with survey vessel work.</p>
  </article>
  <div class="job-listing" data-requisition-id="R0031974">
    <a href="https://fugro.wd3.myworkdayjobs.com/en-US/FugroCareers/job/Houston-TX/Field-Geologist_R0031974">Field Geologist - Land</a>
    <span class="company">Fugro</span>
    <span class="location">Houston, TX</span>
    <span class="salary">USD 95,000 per year</span>
  </div>
  <div class="job-item">
    <div class="title-wrap"><a href="https://careers.example.com/jobs/geotechnical-engineer/4001234">Geotechnical Engineer</a></div>
    <div class="meta">
      <span class="company">North Atlas Geo</span>
      <span class="location">Toronto, Canada</span>
      <span class="salary">CAD 95,000 per year</span>
      <span class="posted">2026-12-18</span>
    </div>
    <p>Permanent geotechnical engineering role.</p>
  </div>
  <article class="job-card" data-job-id="GOV-9001">
    <h3><a href="https://careers.example.org/careers/jobs/graduate-geologist">Graduate Geologist</a></h3>
    <span class="company">Public Geoscience Agency</span>
    <span class="location">Edinburgh</span>
    <span class="salary">£33,000 per year</span>
    <span class="job-id">Reference: GOV-9001</span>
    <p>Hybrid graduate geologist role.</p>
  </article>
</main>
"""

REED_JOBS_PAGE = """
<h1>Offshore Geotechnical Engineer jobs</h1>
<header>
  <nav>
    <a href="https://www.reed.co.uk/account/jobs/shortlisted-jobs">You haven't saved any jobs yet</a>
    <a href="https://www.reed.co.uk/account/jobs/applications">Jobs applied for</a>
    <a href="https://www.reed.co.uk/account/jobs/job-alerts">Your searches and alerts</a>
  </nav>
</header>
<aside>
  <a href="https://www.reed.co.uk/jobs/site-engineer-jobs">Site Engineer jobs</a>
  <a href="https://www.reed.co.uk/jobs/offshore-geotechnical-engineer-jobs-in-west-midlands-county?keywords=offshore+geotechnical+engineer&amp;locationName=West+Midlands">Offshore Geotechnical Engineer Jobs in West Midlands</a>
  <a href="https://www.reed.co.uk/jobs/offshore-geotechnical-engineer-jobs?keywords=offshore+geotechnical+engineer">Offshore Geotechnical Engineer</a>
</aside>
<main id="results">
  <div class="result-row">
    <div class="title-wrap"><a href="https://www.reed.co.uk/jobs/offshore-sub-agent/57670603">Offshore Sub Agent</a></div>
    <div class="meta">
      <span class="company">Sub Agent Geotech Ltd</span>
      <span class="location">Aberdeen</span>
      <span class="salary">£350 - £400 per day</span>
      <span class="posted">3 days ago</span>
    </div>
    <p>Offshore geotechnical survey support and seabed investigation.</p>
  </div>
  <div class="result-row">
    <div class="title-wrap"><a href="https://www.reed.co.uk/jobs/geotechnical-engineer-chartership-support/57632209">Geotechnical Engineer (Chartership Support)</a></div>
    <div class="meta">
      <span class="company">GroundWorks Consultancy</span>
      <span class="location">London</span>
      <span class="salary">£42,000 per year</span>
      <span class="posted">1 day ago</span>
    </div>
    <p>Hybrid ground investigation and factual reporting role with chartership support.</p>
  </div>
  <div class="result-row">
    <div class="title-wrap"><a href="https://www.reed.co.uk/jobs/geotechnical-engineer/57678769?utm_source=reed">Geotechnical Engineer</a></div>
    <div class="meta">
      <span class="company">North Sea Geo Ltd</span>
      <span class="location">Leeds</span>
      <span class="salary">£38,000 per year</span>
      <span class="requisition">Requisition ID: REQ-9911</span>
      <span class="posted">2 days ago</span>
    </div>
    <p>On-site geotechnical engineering role with ground investigation.</p>
  </div>
</main>
<nav aria-label="Pagination">
  <ul>
    <li><a href="/reed-jobs?page=1">1</a></li>
    <li><a href="/reed-jobs?page=2" class="pagination__next" aria-label="Next page" title="Go to next page">›</a></li>
  </ul>
</nav>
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

JOB_DETAIL_PAGE = """
<h1>Graduate Engineering Geologist</h1>
<div class="company">North West Geoscience Ltd</div>
<div class="location">Blackpool, Lancashire</div>
<div class="salary">£36,000 - £40,000 per year</div>
<div class="job-description">
<p>Entry-level graduate engineering geologist role supporting ground investigation,
borehole logging, trial pits and factual reporting. Full UK driving licence required.
BSc in Geology or Geoscience essential. Experience with logging software desirable.</p>
<p>You will work with a supportive team and receive structured training and career progression.</p>
</div>
<a class="apply" href="/ats/simple">Apply now</a>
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


INDEED_SMART_APPLY_FORM = """
<h1>Indeed Smart Apply — mock</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="indeed-profile">
  <label for="i_name">Full name</label><input id="i_name" name="full_name">
  <label for="i_email">Email address</label><input id="i_email" name="email" type="email">
  <label for="i_phone">Phone number</label><input id="i_phone" name="phone">
  <label for="i_rtw">Do you have the right to work in the UK?</label>
  <select id="i_rtw" name="right_to_work"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_sponsor">Will you require visa sponsorship now or in the future?</label>
  <select id="i_sponsor" name="sponsorship"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_salary">Salary expectations</label><input id="i_salary" name="salary" required>
  <label for="i_notice">Notice period</label><input id="i_notice" name="notice">
  <label for="i_relocate">Are you willing to relocate?</label>
  <select id="i_relocate" name="relocate"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_travel">Are you willing to travel up to 100%?</label>
  <select id="i_travel" name="travel"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_qual">Highest completed qualification</label>
  <select id="i_qual" name="qualification"><option value="">Select</option><option value="bachelors">Bachelor's degree</option><option value="masters">Master's degree</option><option value="phd">PhD</option></select>
  <label for="i_masters">Do you have a Master's degree?</label>
  <select id="i_masters" name="masters"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_licence">Do you have a full UK driving licence?</label>
  <select id="i_licence" name="licence"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_dbs">Are you willing to undergo a DBS check?</label>
  <select id="i_dbs" name="dbs"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_gov">Are you currently employed by a government entity?</label>
  <select id="i_gov" name="gov"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_relgov">Do you have a relative employed by a government entity?</label>
  <select id="i_relgov" name="relgov"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="i_hear">How did you hear about us?</label>
  <select id="i_hear" name="hear"><option value="">Select</option><option value="boards">Job sites / Job boards</option><option value="indeed">Indeed</option><option value="reed">Reed</option><option value="linkedin">LinkedIn</option></select>
  <label for="i_cv">Upload CV</label><input id="i_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</form>
"""

SMARTRECRUITERS_FORM = """
<h1>SmartRecruiters — mock</h1>
<div class="application-form">
  <label for="sr_first">First name</label><input id="sr_first" name="first_name">
  <label for="sr_last">Last name</label><input id="sr_last" name="last_name">
  <label for="sr_email">Email</label><input id="sr_email" name="email" type="email">
  <label for="sr_phone">Mobile phone</label><input id="sr_phone" name="phone">
  <label for="sr_auth">Are you authorised to work in the United Kingdom without sponsorship?</label>
  <select id="sr_auth" name="auth"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_notsponsor">Do you NOT require visa sponsorship now or in the future?</label>
  <select id="sr_notsponsor" name="notsponsor"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_manual">Are you able to drive a manual transmission vehicle?</label>
  <select id="sr_manual" name="manual"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_points">How many penalty points do you have on your driving licence?</label>
  <select id="sr_points" name="points"><option value="">Choose</option><option value="none">None</option><option value="minor">1-2</option><option value="more">3+</option></select>
  <label for="sr_cgeol">Do you hold Chartered Geologist (CGeol) status?</label>
  <select id="sr_cgeol" name="cgeol"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_qual">What is your highest completed academic qualification?</label>
  <select id="sr_qual" name="qual"><option value="">Choose</option><option value="bachelor">Bachelor's degree</option><option value="master">Master's degree</option><option value="phd">PhD</option></select>
  <label for="sr_subject">What is your Bachelor's degree subject?</label><input id="sr_subject" name="subject">
  <label for="sr_conv">Do you have an unspent criminal conviction?</label>
  <select id="sr_conv" name="conv"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_current_sc">Do you currently hold security clearance?</label>
  <select id="sr_current_sc" name="current_sc"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_bpss">Are you willing to undergo BPSS checks?</label>
  <select id="sr_bpss" name="bpss"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_talent">Do you consent to joining our talent pool?</label>
  <select id="sr_talent" name="talent"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_eth">How would you describe your ethnicity?</label>
  <select id="sr_eth" name="ethnicity"><option value="">Choose</option><option value="w1">White – Any other white background</option><option value="w2">White – English</option><option value="a">Asian</option><option value="b">Black</option></select>
  <label for="sr_gender_same">Gender identity matches sex assigned at birth?</label>
  <select id="sr_gender_same" name="gender_same"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_pronouns">Preferred pronouns</label>
  <select id="sr_pronouns" name="pronouns"><option value="">Choose</option><option value="he">He/Him</option><option value="she">She/Her</option><option value="they">They/Them</option></select>
  <label for="sr_sexuality">Sexual orientation</label>
  <select id="sr_sexuality" name="sexuality"><option value="">Choose</option><option value="het">Heterosexual</option><option value="gay">Gay/Lesbian</option><option value="bi">Bisexual</option></select>
  <label for="sr_religion">Religion</label>
  <select id="sr_religion" name="religion"><option value="">Choose</option><option value="christian">Christian</option><option value="none">No religion</option><option value="other">Other</option></select>
  <label for="sr_marital">Marital status</label>
  <select id="sr_marital" name="marital"><option value="">Choose</option><option value="married">Married</option><option value="single">Single</option></select>
  <label for="sr_disability">Do you have a disability?</label>
  <select id="sr_disability" name="disability"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_veteran">Are you a veteran?</label>
  <select id="sr_veteran" name="veteran"><option value="">Choose</option><option value="y">Yes</option><option value="n">No</option></select>
  <label for="sr_cv">Upload CV</label><input id="sr_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</div>
"""

EPLOY_FORM = """
<h1>Eploy — mock</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="eploy-profile">
  <label for="e_china">Are you a resident of Mainland China?</label>
  <select id="e_china" name="china"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_ukeu">Are you a resident of the UK or a European country?</label>
  <select id="e_ukeu" name="ukeu"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_since">When did your continuous UK residence begin?</label><input id="e_since" name="since">
  <label for="e_years">How many years have you lived in the UK?</label><input id="e_years" name="years">
  <label for="e_nat">Nationality</label><input id="e_nat" name="nationality">
  <label for="e_country">Country of residence</label><input id="e_country" name="country">
  <label for="e_weekend">Are you available to work weekends?</label>
  <select id="e_weekend" name="weekend"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_nights">Are you available to work night shifts?</label>
  <select id="e_nights" name="nights"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_overtime">Are you willing to work overtime?</label>
  <select id="e_overtime" name="overtime"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_fixed">Are you willing to work on a fixed-term contract?</label>
  <select id="e_fixed" name="fixed"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_perm">Are you seeking permanent employment?</label>
  <select id="e_perm" name="perm"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_part">Are you available for part-time employment?</label>
  <select id="e_part" name="part"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_full">Are you available for full-time employment?</label>
  <select id="e_full" name="full"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_train">Are you willing to undertake training?</label>
  <select id="e_train" name="train"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_addqual">Willing to obtain additional qualifications?</label>
  <select id="e_addqual" name="addqual"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_prev">Permission to contact previous employers?</label>
  <select id="e_prev" name="prev"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_cur">Permission to contact current employer before job offer?</label>
  <select id="e_cur" name="cur"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_retain">Consent to retain CV for future opportunities?</label>
  <select id="e_retain" name="retain"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_talent">Consent to join talent pool?</label>
  <select id="e_talent" name="talent"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_contact">Preferred contact method</label>
  <select id="e_contact" name="contact"><option value="">Select</option><option value="email">Email</option><option value="phone">Phone</option><option value="post">Post</option></select>
  <label for="e_notice">What is your notice period?</label><input id="e_notice" name="notice">
  <label for="e_reloc">Are you willing to relocate?</label>
  <select id="e_reloc" name="reloc"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_reloc_no">Are you willing to relocate at your own expense?</label>
  <select id="e_reloc_no" name="reloc_no"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="e_relgov_details">Please provide details of your government-employed relative</label><input id="e_relgov_details" name="relgov_details">
  <label for="e_cv">Upload CV</label><input id="e_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</form>
"""

WORKDAY_FORM = """
<h1>Workday — mock</h1>
<div data-automation="application-form">
  <label for="w_name">Legal Name</label><input id="w_name" name="legal_name">
  <label for="w_email">Email Address</label><input id="w_email" name="email" type="email">
  <label for="w_auth">Do you have authorization to work in the country where this job is located?</label>
  <select id="w_auth" name="auth"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_sponsor">Will you now or in the future require sponsorship for employment visa status?</label>
  <select id="w_sponsor" name="sponsor"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_notice">What is your notice period?</label><input id="w_notice" name="notice">
  <label for="w_masters">Do you have a Master's degree?</label>
  <select id="w_masters" name="masters"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_mcompletion">Expected Master's completion</label><input id="w_mcompletion" name="mcompletion">
  <label for="w_edu">What is your highest level of education?</label>
  <select id="w_edu" name="education"><option value="">Select One</option><option value="bachelor">Bachelor's degree</option><option value="master">Master's degree</option><option value="phd">PhD</option></select>
  <label for="w_subject">Bachelor's Degree Subject</label><input id="w_subject" name="subject">
  <label for="w_rqf">UK NARIC / RQF equivalence</label><input id="w_rqf" name="rqf">
  <label for="w_english">English proficiency level</label>
  <select id="w_english" name="english"><option value="">Select One</option><option value="b2">B2 — Upper Intermediate</option><option value="c1">C1</option><option value="b1">B1</option></select>
  <label for="w_memberships">Professional memberships</label><input id="w_memberships" name="memberships">
  <label for="w_cscs">Do you have a CSCS card?</label>
  <select id="w_cscs" name="cscs"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_licence">Do you have a full UK driving licence?</label>
  <select id="w_licence" name="licence"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_clean">Is your driving licence clean?</label>
  <select id="w_clean" name="clean"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_points">Do you have any penalty points on your licence?</label>
  <select id="w_points" name="points"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_own">Do you own a vehicle?</label>
  <select id="w_own" name="own"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_transport">Do you have access to personal transport?</label>
  <select id="w_transport" name="transport"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_van">Are you willing to drive a company van?</label>
  <select id="w_van" name="van"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_gov">Are you currently employed by a government entity?</label>
  <select id="w_gov" name="gov"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_relgov">Do you have a relative employed by a government entity?</label>
  <select id="w_relgov" name="relgov"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_reldetails">Government-employed relative details</label><input id="w_reldetails" name="reldetails">
  <label for="w_dismissed">Have you been dismissed for disciplinary misconduct?</label>
  <select id="w_dismissed" name="dismissed"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_restrict">Do contractual restrictions prevent you joining another employer?</label>
  <select id="w_restrict" name="restrict"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_sc">Are you willing to undergo SC clearance?</label>
  <select id="w_sc" name="sc"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_dv">Are you willing to undergo DV clearance?</label>
  <select id="w_dv" name="dv"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_cur_sc">Do you currently hold SC clearance?</label>
  <select id="w_cur_sc" name="cur_sc"><option value="">Select One</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="w_hear">How did you hear about us?</label>
  <select id="w_hear" name="hear"><option value="">Select One</option><option value="boards">Job boards</option><option value="indeed">Indeed</option><option value="reed">Reed</option><option value="other">Other</option></select>
  <label for="w_cv">Upload CV</label><input id="w_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</div>
"""

SUCCESSFACTORS_FORM = """
<h1>SAP SuccessFactors — mock</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="successfactors-profile">
  <label for="sf_prev">Have you previously worked for AECOM or its subsidiaries?</label>
  <select id="sf_prev" name="prev_aecom"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_refs">I authorize AECOM to contact unlisted references</label>
  <select id="sf_refs" name="authorize_refs"><option value="">Select</option><option value="authorize">Test reference authorization for AECOM</option><option value="decline">Decline</option></select>
  <label for="sf_privacy">I have read and accept the AECOM Global Privacy Notice</label>
  <select id="sf_privacy" name="privacy"><option value="">Select</option><option value="accepted">Test privacy acceptance</option><option value="declined">Declined</option></select>
  <label for="sf_gender_same">Gender identity matches sex assigned at birth?</label>
  <select id="sf_gender_same" name="gender_same"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_firstgen">First-generation university graduate?</label>
  <select id="sf_firstgen" name="firstgen"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_caring">Do you have caring responsibilities?</label>
  <select id="sf_caring" name="caring"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_adjust">Do you require interview adjustments?</label>
  <select id="sf_adjust" name="adjust"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_dbs">Are you willing to undergo a DBS check?</label>
  <select id="sf_dbs" name="dbs"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_bpss">Are you willing to undergo BPSS checks?</label>
  <select id="sf_bpss" name="bpss"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_sc">Are you willing to undergo SC clearance?</label>
  <select id="sf_sc" name="sc"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_dv">Are you willing to undergo DV clearance?</label>
  <select id="sf_dv" name="dv"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_cur_sc">Do you currently hold security clearance?</label>
  <select id="sf_cur_sc" name="cur_sc"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_qual">Highest completed qualification</label>
  <select id="sf_qual" name="qual"><option value="">Select</option><option value="bachelor">Bachelor's degree</option><option value="master">Master's degree</option></select>
  <label for="sf_masters">Do you hold a Master's degree?</label>
  <select id="sf_masters" name="masters"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_cert">Professional certification</label><input id="sf_cert" name="cert">
  <label for="sf_travel">Are you comfortable with occasional travel?</label>
  <select id="sf_travel" name="travel"><option value="">Select</option><option value="yes">Yes</option><option value="no">No</option></select>
  <label for="sf_cv">Upload CV</label><input id="sf_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</form>
"""


LEARNED_FORM = """
<h1>Employer ATS — Learned answers mock</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <input type="hidden" name="flow" value="learned-profile">
  <label for="l_name">Full name</label><input id="l_name" name="full_name">
  <label for="l_colour">What is your favourite colour?</label><input id="l_colour" name="favourite_colour" required>
  <label for="l_passport">Do you hold a valid passport?</label>
  <select id="l_passport" name="valid_passport" required>
    <option value="">Select</option><option value="yes">Yes</option><option value="no">No</option>
  </select>
  <label for="l_prev">Have you previously worked for this employer?</label>
  <select id="l_prev" name="previously_worked" required>
    <option value="">Select</option><option value="yes">Yes</option><option value="no">No</option>
  </select>
  <label for="l_details">Please provide details</label><input id="l_details" name="details" required>
  <label for="l_cv">Upload CV</label><input id="l_cv" type="file" name="cv_file" accept=".docx,.pdf">
  <button type="submit">Submit application</button>
</form>
"""

ASHBY_FORM = """
<h1>Ashby — mock</h1>
<form action="/submit" method="post" enctype="multipart/form-data">
  <label for="ash_name">Full name</label>
  <input id="ash_name" name="full_name" required>
  <label for="ash_email">Email</label>
  <input id="ash_email" name="email" type="email" aria-invalid="true"
         aria-describedby="ash_email_err" value="invalid">
  <div id="ash_email_err" role="alert" class="error">Please enter a valid email</div>
  <label for="ash_country">Country</label>
  <select id="ash_country" name="country">
    <option value="">Select</option>
    <option value="uk" selected>United Kingdom</option>
    <option value="ie">Ireland</option>
  </select>
  <label for="ash_mode">Work arrangement</label>
  <div id="ash_mode" role="combobox" aria-haspopup="listbox" aria-controls="ash_mode_opts"
       aria-label="Work arrangement" tabindex="0">Hybrid</div>
  <ul id="ash_mode_opts" role="listbox">
    <li role="option" data-value="remote">Remote</li>
    <li role="option" data-value="hybrid" aria-selected="true">Hybrid</li>
    <li role="option" data-value="onsite" aria-disabled="true">On-site</li>
  </ul>
  <label><input type="checkbox" name="consent"> I consent to the privacy policy</label>
  <label><input type="radio" name="travel" value="yes" checked> Willing to travel</label>
  <label><input type="radio" name="travel" value="no"> Not willing to travel</label>
  <label for="ash_cv">Upload CV</label>
  <input id="ash_cv" type="file" name="cv_file" accept=".pdf,.docx" style="display:none">
  <input type="password" name="password" aria-label="Password" value="SecretAshby123">
  <input type="hidden" name="csrf" value="hidden-token">
  <button type="submit">Submit application</button>
</form>
<script>
document.querySelectorAll('#ash_mode_opts [role="option"]').forEach(function (opt) {
  opt.addEventListener('click', function () {
    document.querySelectorAll('#ash_mode_opts [role="option"]').forEach(function (o) {
      o.setAttribute('aria-selected', o === opt ? 'true' : 'false');
    });
    var combo = document.getElementById('ash_mode');
    combo.setAttribute('data-value', opt.getAttribute('data-value') || '');
    combo.textContent = opt.textContent;
  });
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

SHADOW_FORM_PAGE = """
<h1>Employer ATS — Shadow DOM form</h1>
<form id="light-form" action="/submit" method="post" enctype="multipart/form-data">
  <input name="full_name" aria-label="Full name" required>
  <input type="email" id="email" name="email" aria-label="Email" aria-invalid="true"
         aria-describedby="email-err" value="bad">
  <div id="email-err" role="alert" class="error">Please enter a valid email</div>
  <input type="tel" name="phone" aria-label="Phone">
  <input type="number" name="years" aria-label="Years experience" value="3">
  <textarea name="cover_note" aria-label="Cover note">Short note</textarea>
  <label for="country">Country</label>
  <select id="country" name="country">
    <option value="">Select</option>
    <option value="uk" selected>United Kingdom</option>
    <option value="ie">Ireland</option>
    <option value="us" disabled>United States (disabled)</option>
  </select>
  <label for="employment_type">Employment type</label>
  <select id="employment_type" name="employment_type">
    <option value="">Select</option>
    <option value="permanent">Permanent</option>
    <option value="contract">Contract</option>
  </select>
  <div id="dependent_fields"></div>
  <input type="checkbox" name="consent" aria-label="I consent to the privacy policy">
  <label><input type="radio" name="travel" value="yes" checked> Willing to travel</label>
  <label><input type="radio" name="travel" value="no"> Not willing to travel</label>
  <input type="file" id="light_cv" name="cv_file" aria-label="CV file" accept=".pdf,.docx" style="display:none">
  <div id="cv-dropzone" class="dropzone" data-dropzone aria-label="CV dropzone">Drag and drop your CV here</div>
  <input type="password" id="pwd" name="password" aria-label="Password" value="SuperSecret123">
  <input type="hidden" name="csrf_token" value="secret-csrf-token">
  <input type="text" name="api_token" aria-label="API token" value="tok_secret_abc">
  <div role="combobox" id="custom_mode" name="custom_mode" aria-label="Custom work mode"
       aria-controls="custom_modes" data-testid="custom-mode">Hybrid</div>
  <ul id="custom_modes" role="listbox">
    <li role="option" data-value="remote">Remote</li>
    <li role="option" data-value="hybrid" aria-selected="true">Hybrid</li>
    <li role="option" data-value="onsite" aria-disabled="true">Onsite (disabled)</li>
  </ul>
  <div id="outer-host"></div>
  <closed-form-host></closed-form-host>
  <button type="submit" aria-label="Submit application">Submit application</button>
  <button type="button" id="next_btn" aria-label="Next step">Next</button>
</form>
<script>
const dep = document.getElementById('employment_type');
const df = document.getElementById('dependent_fields');
dep.addEventListener('change', () => {
  df.innerHTML = '';
  if (dep.value === 'contract') {
    const l = document.createElement('label');
    l.htmlFor = 'contract_end'; l.textContent = 'Contract end date';
    const i = document.createElement('input');
    i.id = 'contract_end'; i.name = 'contract_end'; i.required = true;
    i.setAttribute('aria-label', 'Contract end date');
    df.appendChild(l); df.appendChild(i);
  }
});
const outer = document.getElementById('outer-host').attachShadow({mode: 'open'});
outer.innerHTML = '<div class="outer-wrap"><inner-fields></inner-fields></div>';
class InnerFields extends HTMLElement {
  constructor() {
    super();
    const inner = this.attachShadow({mode: 'open'});
    inner.innerHTML = `
      <label for="sh_first">First name</label>
      <input id="sh_first" name="first_name" data-testid="shadow-first" required>
      <label for="sh_mode">Work mode</label>
      <select id="sh_mode" name="shadow_mode" aria-label="Shadow work mode">
        <option value="">Select</option>
        <option value="remote">Remote</option>
        <option value="hybrid" selected>Hybrid</option>
        <option value="onsite" disabled>Onsite (closed)</option>
      </select>
      <input type="checkbox" id="sh_consent" name="shadow_consent" aria-label="Shadow consent">
      <input type="file" id="sh_cv" name="shadow_cv" accept=".pdf,.docx" aria-label="Shadow CV file">
      <button type="submit">Submit shadow</button>`;
  }
}
customElements.define('inner-fields', InnerFields);
class ClosedFormHost extends HTMLElement {
  constructor() {
    super();
    const s = this.attachShadow({mode: 'closed'});
    s.innerHTML = '<input name="closed_secret" value="closed-secret-value"><button>Closed submit</button>';
  }
}
customElements.define('closed-form-host', ClosedFormHost);
</script>
"""

FRAME_SHADOW_PAGE = """
<h1>Iframe Shadow Form</h1>
<form id="iframe-form" action="/submit" method="post">
  <label for="if_email">Email</label>
  <input id="if_email" name="email" type="email" required>
  <shadow-fields-frame></shadow-fields-frame>
  <button type="submit">Submit iframe</button>
</form>
<script>
class ShadowFieldsFrame extends HTMLElement {
  constructor() {
    super();
    const s = this.attachShadow({mode: 'open'});
    s.innerHTML = `
      <label for="if_shadow_name">Iframe shadow name</label>
      <input id="if_shadow_name" name="shadow_name" required>
      <input type="checkbox" name="iframe_consent" aria-label="Iframe consent">
      <button type="button">Next in shadow</button>`;
  }
}
customElements.define('shadow-fields-frame', ShadowFieldsFrame);
</script>
"""

NESTED_IFRAME_PAGE = """
<h1>Employer ATS — Nested iframe portal</h1>
<iframe id="ats_frame" name="ats_frame" src="/frame-shadow" width="720" height="480"></iframe>
<button type="button" aria-label="Home">Home</button>
"""

JOB_BOARD_PAGE = """
<h1>Job board — mock</h1>
<main id="results">
  <article class="job-card" data-job-id="CARD-1001" data-work-mode="hybrid"
           data-contract-type="permanent">
    <h2><a href="https://uk.indeed.com/viewjob?jk=1111222233334444&utm_source=test">Graduate Geologist</a></h2>
    <span class="company">Rock Labs Ltd</span>
    <span class="location">Blackpool</span>
    <span class="salary">£34,000 per year</span>
    <span class="posted"><time datetime="2026-12-20">20 Dec 2026</time></span>
    <p>Hybrid graduate ground investigation role with logging and reporting.</p>
  </article>
  <article class="job-card" data-requisition-id="REQ-778" data-work-mode="onsite"
           data-contract-type="contract">
    <h2><a href="https://www.reed.co.uk/jobs/field-geologist/57712345">Field Geologist</a></h2>
    <span class="company">Field Geo Ltd</span>
    <span class="location">Lancaster</span>
    <span class="salary">£36,500 - £40,000 per year</span>
    <span class="posted">2 days ago</span>
    <p>On-site field based role with nationwide travel and paid overnight stays.</p>
    <span class="job-id">Job ID: JOB-778</span>
    <span class="requisition">Requisition ID: REQ-778</span>
  </article>
  <article class="job-card">
    <h2><a href="https://example.test/jobs/778899">Offshore Survey Geologist</a></h2>
    <p>Offshore rotation survey role.</p>
  </article>
  <article class="job-card" data-job-id="CARD-1003">
    <h2><a href="/jobs/graduate-geologist/1003">Graduate Geologist</a></h2>
    <span class="company">North Geo Ltd</span>
    <span class="location">Preston</span>
    <span class="salary">£35,000 per year</span>
    <p>Graduate ground investigation role in Preston.</p>
  </article>
  <article class="job-card" data-job-id="CARD-1004">
    <h2><a href="/jobs/graduate-geologist/1004?utm_campaign=test">Graduate Geologist</a></h2>
    <span class="company">South Geo Ltd</span>
    <span class="location">Wigan</span>
    <span class="salary">£37,000 per year</span>
    <p>Similar title but distinct graduate geologist vacancy in Wigan.</p>
  </article>
  <article class="job-card" data-job-id="CARD-1003">
    <h2><a href="/jobs/graduate-geologist/1003?ref=dup">Graduate Geologist</a></h2>
    <span class="company">North Geo Ltd</span>
    <span class="location">Preston</span>
    <span class="salary">£35,000 per year</span>
    <p>Repeated card instance that must be deduplicated.</p>
  </article>
  <article class="job-card">
    <h2><a href="https://uk.indeed.com/viewjob?jk=1111222233334444&utm_source=dup">Graduate Geologist</a></h2>
    <span class="company">Rock Labs Ltd</span>
    <span class="location">Blackpool</span>
    <p>Exact canonical link repeated from the first card.</p>
  </article>
  <jobs-shadow></jobs-shadow>
</main>
<pagination-shadow></pagination-shadow>
<script>
class JobsShadow extends HTMLElement {
  constructor() {
    super();
    const s = this.attachShadow({mode: 'open'});
    s.innerHTML = `
      <article class="job-card" data-job-id="SHADOW-2001" data-contract-type="permanent">
        <h2><a href="https://www.cv-library.co.uk/job/225925283/geotechnical-engineer">Geotechnical Engineer</a></h2>
        <span class="company">Shadow Geo Ltd</span>
        <span class="location">Preston</span>
        <span class="salary">£40,000 per annum</span>
        <span class="posted">Posted 2026-12-18</span>
        <p>Remote geotechnical engineering role with ground investigation and reporting.</p>
      </article>`;
  }
}
customElements.define('jobs-shadow', JobsShadow);
class PaginationShadow extends HTMLElement {
  constructor() {
    super();
    const s = this.attachShadow({mode: 'open'});
    s.innerHTML = `
      <nav aria-label="Pagination">
        <a href="?page=0" aria-label="Previous page">Previous</a>
        <a rel="next" href="/job-board?page=2">Next</a>
      </nav>`;
  }
}
customElements.define('pagination-shadow', PaginationShadow);
</script>
"""

AMBIGUOUS_FORM = """
<h1>Employer ATS — Ambiguous submission</h1>
<form action="/submit-ambiguous" method="post">
  <input type="hidden" name="flow" value="ambiguous">
  <label for="a_name">Full name</label><input id="a_name" name="full_name" aria-label="Full name">
  <button type="submit" aria-label="Submit application">Submit application</button>
</form>
"""

VALIDATION_FORM = """
<h1>Employer ATS — Validation submission</h1>
<form id="vf" action="/submit" method="post">
  <input type="hidden" name="flow" value="validation">
  <label for="v_email">Email</label>
  <input id="v_email" name="email" type="email" aria-label="Email">
  <div id="err" role="alert"></div>
  <button type="submit" aria-label="Submit application">Submit application</button>
</form>
<script>
document.getElementById('vf').addEventListener('submit', (e) => {
  const email = document.getElementById('v_email');
  if (!email.value.trim()) {
    e.preventDefault();
    document.getElementById('err').textContent = 'Please enter your email before submitting';
  }
});
</script>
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
        elif path == "/reed-jobs":
            self._send(200, _page("Reed jobs mock", REED_JOBS_PAGE))
        elif path == "/multi-board":
            self._send(200, _page("Multi-board mock", MULTI_BOARD_PAGE))
        elif path == "/jobs-empty":
            self._send(200, _page("No jobs", JOBS_EMPTY_PAGE))
        elif path == "/job-detail":
            self._send(200, _page("Graduate Engineering Geologist", JOB_DETAIL_PAGE))
        elif path == "/large":
            inputs = "".join(
                f"<label>Field {i} for large form</label><input name='f{i}' value='v{i}'>"
                for i in range(80)
            )
            selects = "".join(
                f"<label>Select {i}</label><select name='s{i}'>"
                + "".join(f"<option value='o{j}'>Option number {j}</option>" for j in range(25))
                + "</select>"
                for i in range(20)
            )
            body = "<h1>Large form</h1><p>" + ("Long page text for compaction. " * 250) + "</p>" + inputs + selects
            self._send(200, _page("Large form", body))
        elif path == "/smart-apply":
            self._send(200, _page("Smart Apply", SMART_APPLY_PAGE))
        elif path == "/ats/indeed-smart-apply":
            self._send(200, _page("Indeed Smart Apply mock", INDEED_SMART_APPLY_FORM))
        elif path == "/ats/smartrecruiters":
            self._send(200, _page("SmartRecruiters mock", SMARTRECRUITERS_FORM))
        elif path == "/ats/eploy":
            self._send(200, _page("Eploy mock", EPLOY_FORM))
        elif path == "/ats/workday":
            self._send(200, _page("Workday mock", WORKDAY_FORM))
        elif path == "/ats/successfactors":
            self._send(200, _page("SuccessFactors mock", SUCCESSFACTORS_FORM))
        elif path == "/ats/ashby":
            self._send(200, _page("Ashby mock", ASHBY_FORM))
        elif path == "/ats/learned-form":
            self._send(200, _page("Learned answers mock", LEARNED_FORM))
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
        elif path == "/ambiguous-submit":
            self._send(200, _page("Ambiguous ATS", AMBIGUOUS_FORM))
        elif path == "/validation-submit":
            self._send(200, _page("Validation ATS", VALIDATION_FORM))
        elif path == "/shadow-form":
            self._send(200, _page("Shadow Form ATS", SHADOW_FORM_PAGE))
        elif path == "/nested-iframe":
            self._send(200, _page("Nested iframe ATS", NESTED_IFRAME_PAGE))
        elif path == "/frame-shadow":
            self._send(200, _page("Iframe Shadow Form", FRAME_SHADOW_PAGE))
        elif path == "/complex-form":
            inputs = "".join(
                f"<label for='cf{i}'>Field {i}</label>"
                f"<input id='cf{i}' name='f{i}'{' required' if i < 10 else ''}>"
                for i in range(90)
            )
            selects = "".join(
                f"<label for='cs{i}'>Select {i}</label><select id='cs{i}' name='s{i}'>"
                + "".join(
                    f"<option value='o{j}'{' disabled' if j == 25 else ''}>Option {j}</option>"
                    for j in range(30)
                )
                + "</select>"
                for i in range(10)
            )
            body = (
                "<h1>Complex form</h1>" + inputs + selects
                + "<button type='submit'>Submit complex</button>"
            )
            self._send(200, _page("Complex form", body))
        elif path == "/job-board":
            self._send(200, _page("Job board mock", JOB_BOARD_PAGE))
        elif path == "/complex-jobs":
            cards_html = []
            for i in range(30):
                cards_html.append(
                    f"<article class='job-card' data-job-id='CX-{i:03d}' "
                    f"data-work-mode='{'remote' if i % 2 else 'hybrid'}' "
                    f"data-contract-type='permanent'>"
                    f"<h2><a href='https://example.test/jobs/complex-{i}'>Complex Geologist Role {i}</a></h2>"
                    f"<span class='company'>Complex Employer {i} Ltd</span>"
                    f"<span class='location'>Location {i}</span>"
                    f"<span class='salary'>£{30000 + i * 500:,} per year</span>"
                    f"<p>{'Long description snippet text for pagination and filter coverage. ' * 6}</p>"
                    "</article>"
                )
            body = "<h1>Complex job board</h1><main>" + "".join(cards_html) + "</main>"
            self._send(200, _page("Complex job board", body))
        elif path == "/state":
            body = json.dumps({"submissions": state["submissions"]}).encode("utf-8")
            self._send(200, body, "application/json")
        else:
            self._send(404, _page("Not found", "<h1>Not found</h1>"))

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/submit", "/submit-ambiguous"):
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
        if path == "/submit-ambiguous":
            body_html = (
                "<h1>Request logged</h1>"
                "<div id='note'>The portal changed page but did not display confirmation text.</div>"
            )
            self._send(200, _page("Request logged", body_html))
            return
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
            "<div id='reference'>Reference: APP-2026-0042</div>"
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
