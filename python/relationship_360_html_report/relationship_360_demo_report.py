"""
client360_report.py - Relationship Explorer demo builder

Single-file Civis Platform Python Script that rebuilds the "360 Relationship
Explorer" app for any mock client. It:

  1. Reads a contact table (CONTACT_TABLE).
  2. Generates a synthetic conversation history for a share of those contacts
     and writes it to CONVERSATION_TABLE, or, if SKIP_CONVERSATION_GENERATION
     is true, reads the conversations already in that table.
  3. Renders one self-contained interactive HTML page (search, one tab per
     taxonomy column, audience builder with CSV export, contact cards with
     conversation history and a session-only "log a conversation" form, and a
     data health page).
  4. Publishes it as a Civis HTML report (creates it on the first run, then
     updates the same report on later runs via the REPORT_ID parameter).

Parameters are read from environment variables, which is how Civis Platform
passes Python Script parameters:

  DB_NAME                       Civis database name (not DATABASE: reserved)
  CONTACT_TABLE                 schema.table of contacts, e.g. edw_marts.contacts
  CONVERSATION_TABLE            schema.table to write/read conversations
  TAXONOMY_COLUMNS              JSON object of column -> tab label, e.g.
                                {"job_title_level": "By seniority",
                                 "org_category": "By organization type"}
  ORG_NAME                      client organization name shown in the app
  APP_TITLE                     title of the app / report
  REQUIRE_JOB_TITLE             only include contacts with a job title (default true)
  SKIP_CONVERSATION_GENERATION  true to reuse existing conversations (default false)
  CONVERSATION_SHARE            share of contacts given conversations (default 0.15)
  RANDOM_SEED                   seed for repeatable fake history (default 42)
  REPORT_ID                     set automatically after the first run

Local testing without Civis: set CONTACTS_CSV to a CSV of contacts. The
conversations are then written to / read from CONVERSATIONS_CSV
(default conversations.csv) and the page is written to a local HTML file.

Templates use str.format(), not Jinja (Jinja2 is not installed in Civis
Platform's plain Python Script environment). The page's CSS and JavaScript
are passed into the template as values, so their braces never collide with
str.format() placeholders.
"""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import hashlib
import json
import os
import re
from pathlib import Path

import numpy as np
import pandas as pd

try:
    import civis
except ImportError:  # local testing without the civis package
    civis = None

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REPORT_DIR = Path(__file__).resolve().parent
OUTPUT_FILENAME = "client360_report.html"

# Columns the app knows how to display. Any that are missing from the
# contact table are simply left blank in the app.
CONTACT_COLUMNS = [
    "contact_id", "record_id", "first_name", "last_name", "full_name", "email",
    "phone", "country", "job_title", "job_title_level", "organization",
    "org_category", "is_important_person", "is_important_role",
    "importance_reasons", "recent_touchpoints", "source_list_count",
    "is_shared_inbox", "lifetime_giving_bucket", "last_gift_date",
    "unf_relationship_owner", "team", "list_owner",
]
BOOL_COLUMNS = ["is_important_person", "is_important_role", "is_shared_inbox"]

DEFAULT_TAXONOMY = {
    "job_title_level": "By seniority",
    "org_category": "By organization type",
    "team": "By team",
}

# Synthetic conversation building blocks.
CONVERSATION_TYPES = ["Meeting", "Call", "Email", "Event", "Coffee", "Video call"]
CONVERSATION_TYPE_WEIGHTS = [0.28, 0.22, 0.2, 0.14, 0.08, 0.08]
TOPICS = [
    "Annual giving", "Program partnership", "Board engagement", "Event follow-up",
    "Policy briefing", "Grant renewal", "Data sharing", "Major gift",
    "Advocacy campaign", "Annual report", "Introductions", "Research collaboration",
    "Sponsorship", "Volunteer leadership", "Strategic planning",
]
SUMMARY_TEMPLATES = [
    "{logger} met with {first} to discuss {t1}. {first} was positive and asked for more detail on {t2}.",
    "Catch-up with {first} at {org}. Main focus was {t1}; also touched on {t2}.",
    "{first} reached out about {t1}. Agreed to keep {org} updated as plans firm up.",
    "Introductory conversation with {first} ({title}). Interested in {t1} and open to a follow-up on {t2}.",
    "Discussed {t1} with {first}. {org} is weighing timing; {first} suggested revisiting after next quarter.",
    "Brief check-in with {first} after the event. Strong interest in {t1}.",
    "{first} shared an update on {org}'s priorities. Overlap with our work on {t1} and {t2}.",
]
FOLLOW_UP_TEMPLATES = [
    "Send one-pager on {t1}", "Schedule follow-up call", "Introduce to program team",
    "Share event invitation", "Send briefing materials on {t1}",
    "Draft proposal for {t1}", "Loop in leadership on {t1}",
]
VISIBILITY = ["Team", "Organization", "Private"]
VISIBILITY_WEIGHTS = [0.6, 0.3, 0.1]
FALLBACK_STAFF = ["Jordan Lee", "Priya Shah", "Marcus Bell", "Elena Ruiz", "Sam Okafor"]
HISTORY_DAYS = 540  # conversations are spread over roughly the last 18 months

TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$")

# ---------------------------------------------------------------------------
# Templates (str.format placeholders only; CSS/JS/data arrive as values)
# ---------------------------------------------------------------------------

STYLES_CSS = """
:root{--side:#0B2A44;--bg:#F7F5F1;--card:#fff;--line:#E5E1D8;--ink:#1A2433;--text:#374151;--muted:#6B7280;
--link:#1565A5;--bar:#1D6AA5;--track:#EFEAE1;--chip:#EAF2FA;--serif:"Source Serif 4",Georgia,serif}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--text);font-size:14px;line-height:1.45}
a,.link{color:var(--link);cursor:pointer;text-decoration:none;background:none;border:0;font:inherit;padding:0;text-align:left}
a:hover,.link:hover{text-decoration:underline}
.app{display:grid;grid-template-columns:224px 1fr;min-height:100vh}
#side{background:var(--side);color:#E5ECF3;border-top:4px solid #1E88D8;display:flex;flex-direction:column;position:sticky;top:0;height:100vh}
.brand{padding:18px 19px 10px}
.logo{background:#fff;color:#1565A5;font-family:var(--serif);font-size:15px;line-height:1.1;text-align:center;padding:10px 8px;border-radius:2px;letter-spacing:.02em;text-transform:uppercase}
.apptitle{font-family:var(--serif);font-size:22px;color:#fff;margin-top:18px;line-height:1.15}
.appsub{font-size:13px;color:#B8C6D4;margin-top:4px}
.navs{padding:8px 0}
.nav{display:flex;align-items:center;gap:10px;width:100%;background:none;border:0;color:#D7E0EA;font:inherit;font-size:14.5px;padding:9px 19px;cursor:pointer;text-align:left}
.nav:hover{color:#fff}.nav.on{color:#fff;font-weight:600}
.nav svg{width:17px;height:17px;flex:none}
.navlabel{font-size:11px;letter-spacing:.06em;color:#93A4B5;padding:14px 19px 4px;text-transform:uppercase}
.sidefoot{margin-top:auto;border-top:1px solid #1F3E5A;padding:14px 19px;font-size:12px;color:#AFC0D0;display:grid;gap:6px}
.col{min-width:0}
.top{border-bottom:1px solid var(--line);padding:9px 23px;display:flex;align-items:center;gap:12px;min-height:40px}
.top .crumb{font-size:13px;color:var(--muted)}
.gsearch{position:relative;width:460px;max-width:100%}
.gsearch input[type=text]{width:100%;padding:8px 12px 8px 36px}
.gsearch svg,.hsearch svg{position:absolute;left:12px;top:50%;transform:translateY(-50%);width:16px;height:16px;color:#6B7280}
main{padding:20px 23px 40px;max-width:1180px}
input[type=text],input[type=date],select,textarea{font:inherit;color:var(--ink);border:1px solid #D6D1C7;border-radius:3px;padding:7px 10px;background:#fff}
select{padding-right:6px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:3px;margin-bottom:20px}
.pbody{padding:16px 16px}
.phead{display:flex;justify-content:space-between;align-items:center;padding:14px 16px;border-bottom:1px solid var(--line);gap:12px}
h1.serif,h2.serif,.serif{font-family:var(--serif);color:var(--ink);font-weight:600}
h1.page{font-family:var(--serif);font-weight:500;font-size:28px;color:var(--ink);margin:6px 0 8px}
.lede{max-width:740px;color:var(--text);font-size:15px;margin-bottom:20px}
h2.serif{font-size:16px}
.hero{padding:30px 32px 28px}
.hero h1{font-family:var(--serif);font-weight:500;font-size:30px;color:var(--ink)}
.hero p.lede{margin:10px 0 20px}
.hsearch{position:relative;max-width:744px}
.hsearch input[type=text]{width:100%;padding:14px 14px 14px 40px;font-size:16px}
.try{font-size:13px;margin-top:9px;color:var(--muted)}
.divider{border-top:1px solid var(--line);margin:22px 0 20px}
.eyebrow{font-size:11.5px;font-weight:600;letter-spacing:.06em;color:#4B5563;text-transform:uppercase}
.examples{display:grid;grid-template-columns:repeat(3,minmax(0,258px));gap:12px;margin-top:10px}
.ex{display:flex;gap:12px;background:#F7F5F1;border:1px solid var(--line);border-radius:3px;padding:11px 12px 14px;text-align:left;font:inherit;cursor:pointer;color:inherit}
.ex:hover{border-color:#BFC9D6}
.av{flex:none;width:36px;height:36px;border-radius:50%;background:#0F3B5F;color:#fff !important;font-family:var(--serif);font-size:13px;display:flex;align-items:center;justify-content:center}
.av.big{width:64px;height:64px;font-size:22px}
.ex .nm{font-weight:600;color:var(--ink);font-size:15px}
.ex .tt{color:var(--link);font-size:13px;margin:2px 0}
.ex .mt{font-size:12.5px;color:var(--muted)}
.seg{display:flex;gap:4px;flex-wrap:wrap}
.seg button{font:inherit;font-size:13px;border:1px solid var(--line);background:#fff;border-radius:3px;padding:5px 12px;cursor:pointer;color:var(--ink)}
.seg button.on{border-color:#1565A5;background:#EEF4FB}
.note{font-size:13.5px;color:var(--muted);margin-bottom:10px}
.bars{display:grid;gap:4px}
.bar{display:grid;grid-template-columns:210px minmax(120px,450px) 80px;gap:10px;align-items:center;background:none;border:0;font:inherit;color:var(--text);text-align:left;padding:2px 0;cursor:pointer}
.bar:hover .lbl{color:var(--link)}
.bar .lbl{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.track{display:block;background:var(--track);height:13px}
.fill{display:block;height:100%;background:var(--bar)}
.num{font-variant-numeric:tabular-nums;color:var(--ink);font-size:13px;white-space:nowrap}
.num span{color:var(--muted);margin-left:3px}
.btn{font:inherit;border:1px solid #D6D1C7;background:#fff;border-radius:3px;padding:7px 12px;cursor:pointer;color:var(--ink);display:inline-flex;align-items:center;gap:6px}
.btn:hover{border-color:#9AA6B2}
.btn.primary{background:#0F3B5F;border-color:#0F3B5F;color:#fff}
.btn:disabled{opacity:.45;cursor:default}
.filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;padding:14px 16px;border-bottom:1px solid var(--line)}
.filters label{display:grid;gap:5px}
.filters .eyebrow{font-size:11px}
table{width:100%;border-collapse:collapse}
th{text-align:left;font-size:11px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:#4B5563;background:#F7F5F1;padding:9px 10px;border-bottom:1px solid var(--line)}
td{padding:10px 10px;border-bottom:1px solid #EFEBE4;vertical-align:top}
td .sub{font-size:12.5px;color:var(--muted);max-width:300px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{display:inline-block;font-size:12px;border:1px solid #D9D4CA;border-radius:2px;padding:1px 6px;margin:0 4px 4px 0;color:#374151;background:#fff}
.pill.blue{background:var(--chip);border-color:#D2E2F2;color:#174E7E}
.nr{display:inline-block;font-size:12px;border:1px dashed #BDB6AA;border-radius:2px;padding:0 6px;color:#6B7280;font-family:var(--serif)}
.pager{display:flex;justify-content:space-between;align-items:center;padding:12px 12px;font-size:13px;color:var(--muted)}
.pager .pg{display:flex;align-items:center;gap:6px;color:var(--ink)}
.pager .btn{padding:3px 8px}
.chip{display:inline-flex;align-items:center;gap:8px;background:#EEF4FB;border:1px solid #CFE0F1;border-radius:3px;padding:4px 10px;font-size:13px;margin:12px 16px 0}
.crumbs{display:flex;align-items:center;gap:8px;font-size:13.5px;padding:0 0 14px;margin:-6px 0 18px;border-bottom:1px solid var(--line)}
.crumbs .btn{padding:3px 9px;font-size:13px}
.profile{padding:20px 24px}
.ptop{display:flex;gap:20px;align-items:flex-start}
.pname{font-family:var(--serif);font-size:28px;color:var(--ink);font-weight:500;line-height:1.1}
.prow{margin-top:5px;font-size:15px;color:var(--ink)}
.pmail{margin-top:6px;color:#4B5563;font-size:14px}
.pside{margin-left:auto;display:grid;grid-template-columns:auto auto;gap:10px 28px;font-size:13px}
.pside .k,.kpi .k{font-size:11px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:#4B5563}
.pside .v{color:var(--ink)}
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;border-top:1px solid var(--line);margin-top:20px;padding-top:16px}
.kpi .v{font-family:var(--serif);font-size:21px;color:var(--ink);margin:4px 0 2px;line-height:1.2}
.kpi .s{font-size:12.5px;color:var(--muted)}
.two{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:16px;align-items:start}
.two.even{grid-template-columns:1fr 1fr}
.small{font-size:12.5px;color:var(--muted)}
.conv{padding:12px 0;border-top:1px solid #EFEBE4}
.conv:first-child{border-top:0}
.conv .h{display:flex;justify-content:space-between;gap:10px}
.form{display:grid;gap:10px;margin-bottom:16px}
.form textarea{width:100%;min-height:90px;resize:vertical}
.form .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.dl2{display:grid;grid-template-columns:1fr 1fr;gap:14px 20px}
.dl2 .k{font-size:11px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;color:#4B5563;margin-bottom:2px}
.others a{display:block;margin-top:8px}
.big{font-family:var(--serif);font-size:38px;color:var(--ink);line-height:1.1}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:16px 20px;margin-bottom:14px}
.stats .v{font-family:var(--serif);font-size:21px;color:var(--ink)}
.mini{display:grid;grid-template-columns:1fr 18px 50px;gap:8px;align-items:center;font-size:13.5px;margin:4px 0}
.mini .track{height:10px}
.sect{margin:12px 0 4px}
.cond{border:1px solid var(--line);background:#FAF9F6;border-radius:3px;padding:12px 14px;margin-bottom:10px}
.cond .fld{display:grid;grid-template-columns:170px 1fr;gap:10px;margin:6px 0;align-items:start}
.togg{display:flex;flex-wrap:wrap;gap:4px}
.togg button{font:inherit;font-size:12.5px;border:1px solid #D9D4CA;background:#fff;border-radius:2px;padding:2px 8px;cursor:pointer;color:var(--ink)}
.togg button.on{background:#0F3B5F;border-color:#0F3B5F;color:#fff}
.chk{display:inline-flex;gap:6px;align-items:center;cursor:pointer}
.review{display:flex;justify-content:space-between;padding:9px 0;border-top:1px solid #EFEBE4;cursor:pointer;background:none;border-left:0;border-right:0;border-bottom:0;width:100%;font:inherit;color:var(--ink);text-align:left}
.review:first-of-type{border-top:0}
.review:hover{color:var(--link)}
.review .num{color:var(--muted)}
.hb{display:grid;grid-template-columns:190px 1fr 90px;gap:10px;align-items:center;margin:5px 0;font-size:13.5px;color:var(--ink)}
.mono{font-family:ui-monospace,Menlo,monospace;font-size:12.5px}
#toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%);background:#0F3B5F;color:#fff;padding:10px 16px;border-radius:4px;display:none;z-index:9}
"""

APP_JS = r"""
(async function(){
async function loadData(){
  // Data is gzipped + base64 encoded by the Python script to keep the page small.
  const bin = atob(document.getElementById('app-data').textContent.trim());
  const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
  return JSON.parse(await new Response(stream).text());
}
const D = await loadData();
const C = D.config, P = D.people, CONV = D.conversations, TAX = C.taxonomies;
const LVL = TAX[0];
const has = col => C.columns.includes(col);
const byId = new Map(P.map(p => [String(p.contact_id), p]));
const PAGE = 15;
const S = {view:'people', q:'', showDir:false, filt:{}, giving:'', keyOnly:'', special:null, page:0, distTax:0,
  person:null, org:null, hist:[], opage:0,
  aud:{}, audImp:false, audNoShared:true, audConv:'any', audPage:0,
  orgQ:'', orgType:'', orgTwo:false, orgPage:0};

/* ---------- helpers ---------- */
const esc = v => v == null ? '' : String(v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const blank = v => v == null || String(v).trim() === '';
const NR = '<span class="nr">Not recorded</span>';
const show = v => blank(v) ? NR : esc(v);
const val = (p, col) => blank(p[col]) ? 'Not recorded' : String(p[col]);
const fmt = n => Number(n).toLocaleString();
const pct = (a, b) => b ? Math.round(100 * a / b) + '%' : '0%';
const short = l => { const s = l.replace(/^By /i, ''); return s.charAt(0).toUpperCase() + s.slice(1); };
const nice = c => { const t = TAX.find(t => t.col === c); if (t) return short(t.label); if (c === 'unf_relationship_owner') return 'Relationship owner'; const s = c.replace(/_/g, ' '); return s.charAt(0).toUpperCase() + s.slice(1); };
const firstVal = v => String(v == null ? '' : v).split(';').map(x => x.trim()).filter(Boolean)[0] || '';
const splitVals = v => [...new Set(String(v == null ? '' : v).split(';').map(x => x.trim()).filter(Boolean))];
const joinList = v => { const a = splitVals(v); return a.length < 2 ? (a[0] || '') : a.slice(0, -1).join(', ') + ' and ' + a[a.length - 1]; };
const lowerWord = w => /^[A-Z][a-z]/.test(w) ? w.charAt(0).toLowerCase() + w.slice(1) : w;
const SMALL = new Set(['of', 'the', 'and', 'for', 'de', 'la', 'in', 'on', 'at', 'to']);
const tidyOrg = s => s && s === s.toLowerCase() ? s.split(' ').map((w, i) => i && SMALL.has(w) ? w : w.charAt(0).toUpperCase() + w.slice(1)).join(' ') : s;
const SYSTEM_OWNER = /\b(team|salesforce|system|integration|admin|api|crm)\b/i;
function givingText(v){
  if (blank(v)) return 'No giving information is recorded.';
  const s = String(v).trim();
  if (/^\$?0+(\.0+)?$/.test(s) || /no gift/i.test(s)) return 'No gifts are recorded.';
  return `Their lifetime giving is in the ${esc(s)} range.`;
}
// "the" for one-of-a-kind roles, otherwise "a"/"an" by sound
const UNIQUE_ROLE = /^(chief|president|vice[- ]chair|chair|co-?founder|founder|ceo|cfo|coo|executive director|director general|managing director|managing partner|mayor|governor|head of|secretary[- ]general|deputy secretary[- ]general)\b/i;
function titleArticle(t){
  if (UNIQUE_ROLE.test(t)) return 'the';
  if (/^(u[A-Z]|un\b|uni|eu|one\b|use|usu)/i.test(t)) return 'a';
  if (/^(hour|honou?r|heir)/i.test(t)) return 'an';
  return /^[aeiou]/i.test(t) ? 'an' : 'a';
}
// "the" before institution-style names: "the Ember Policy Center", "the City of Port Ellery"
const INSTITUTION = /\b(center|centre|institute|foundation|council|fund|alliance|network|coalition|bank|university|college|department|ministry|office|city|county|republic|trust|nations|association|society|committee|commission|agency|panel|school|forum|federation|organization|organisation|programme|program|initiative|partnership|secretariat|club)\b/i;
const withThe = n => !n || /^the\s/i.test(n) || !INSTITUTION.test(n) ? n : 'the ' + n;
function relTime(d){
  const n = daysAgo(d); if (n === null || n < 0) return '';
  const r = n < 1 ? 'today' : n < 14 ? `${n} day${n === 1 ? '' : 's'} ago` : n < 60 ? `${Math.round(n / 7)} weeks ago` : n < 365 ? `${Math.max(2, Math.round(n / 30.4))} months ago` : n < 730 ? 'about a year ago' : `${Math.round(n / 365)} years ago`;
  return ` (${r})`;
}
const name = p => [firstVal(p.first_name), firstVal(p.last_name)].filter(Boolean).join(' ') || firstVal(p.full_name) || '(no name)';
const first = p => firstVal(p.first_name) || name(p).split(' ')[0];
const initials = p => { const w = name(p).split(/\s+/).filter(Boolean); return ((w[0]||'')[0] || '') + ((w.length > 1 ? w[w.length-1][0] : '') || ''); };
const isKey = p => p.is_important_person || p.is_important_role;
const convs = p => CONV[String(p.contact_id)] || [];
const lastConv = p => { const c = convs(p); return c.length ? c[0].conversation_date : null; };
const fmtDate = d => { if (!d) return ''; const x = new Date(String(d).slice(0,10) + 'T00:00:00'); return isNaN(x) ? d : x.toLocaleDateString('en-US', {month:'short', day:'numeric', year:'numeric'}); };
const daysAgo = d => d ? Math.floor((new Date(C.today + 'T00:00:00') - new Date(String(d).slice(0,10) + 'T00:00:00')) / 864e5) : null;
const okey = s => (s || '').trim().toLowerCase().replace(/\s+/g, ' ');
P.forEach(p => p.__s = (name(p) + ' ' + (p.organization||'') + ' ' + (p.job_title||'') + ' ' + (p.email||'') + ' ' + (p.team||'')).toLowerCase());
function counts(list, col){
  const m = new Map(); list.forEach(p => { const k = val(p, col); m.set(k, (m.get(k)||0) + 1); });
  return [...m.entries()].sort((a, b) => (a[0]==='Not recorded') - (b[0]==='Not recorded') || b[1] - a[1]);
}
function toast(msg){ const t = document.getElementById('toast'); t.textContent = msg; t.style.display = 'block'; clearTimeout(t._h); t._h = setTimeout(() => t.style.display = 'none', 2600); }
const ICON = {
  people:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.8-3.6 3.4-5.5 6.5-5.5s5.7 1.9 6.5 5.5"/><path d="M16 4.8a3.5 3.5 0 010 6.4M18 14.8c1.9.7 3.1 2.4 3.5 5.2"/></svg>',
  filter:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 4h18l-7 8.5V19l-4 2v-8.5z"/></svg>',
  org:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="4" y="3" width="16" height="18"/><path d="M8 7h2M14 7h2M8 11h2M14 11h2M8 15h2M14 15h2M10 21v-3h4v3"/></svg>',
  health:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 20s-8-4.6-8-10.5A4.5 4.5 0 0112 7a4.5 4.5 0 018 2.5C20 15.4 12 20 12 20z"/><path d="M4 12h4l2-3 3 5 2-2h5"/></svg>',
  search:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>',
  spark:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" width="13" height="13"><path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5L18 18M6 18l2.5-2.5M15.5 8.5L18 6"/></svg>'
};

/* ---------- organizations ---------- */
const ORGTYPE = has('org_category') ? 'org_category' : (TAX[1] ? TAX[1].col : null);
const ORGS = (() => {
  const m = new Map();
  P.forEach(p => { if (blank(p.organization)) return; const k = okey(p.organization);
    if (!m.has(k)) m.set(k, {key:k, spell:new Map(), people:[]});
    const o = m.get(k); o.people.push(p); o.spell.set(p.organization.trim(), (o.spell.get(p.organization.trim())||0) + 1); });
  return [...m.values()].map(o => {
    o.name = [...o.spell.entries()].sort((a, b) => b[1] - a[1])[0][0];
    o.types = ORGTYPE ? counts(o.people, ORGTYPE).filter(x => x[0] !== 'Not recorded').map(x => x[0]) : [];
    o.teams = has('team') ? counts(o.people, 'team').filter(x => x[0] !== 'Not recorded').map(x => x[0]) : [];
    o.nkey = o.people.filter(isKey).length; o.withConv = o.people.filter(p => convs(p).length).length;
    return o; }).sort((a, b) => b.people.length - a.people.length || a.name.localeCompare(b.name));
})();
const orgOf = p => blank(p.organization) ? null : okey(p.organization);
const orgLink = p => blank(p.organization) ? NR : `<a data-act="org" data-k="${esc(orgOf(p))}">${esc(p.organization)}</a>`;

/* ---------- navigation ---------- */
function go(view, extra){ S.hist.push({view:S.view, person:S.person, org:S.org}); Object.assign(S, {view}, extra || {}); render(); window.scrollTo(0, 0); }
function back(){ const h = S.hist.pop(); Object.assign(S, h || {view:'people'}); render(); }
function renderSide(){
  const parts = C.title.split(' · ');
  const item = (v, icon, label) => `<button class="nav ${S.view===v || (v==='people' && S.view==='person') || (v==='orgs' && S.view==='org') ? 'on' : ''}" data-act="nav" data-v="${v}">${ICON[icon]}${esc(label)}</button>`;
  document.getElementById('side').innerHTML = `<div class="brand"><div class="logo">${esc(C.org)}</div>
    <div class="apptitle">${esc(parts[0])}</div><div class="appsub">${esc(parts.slice(1).join(' · ') || 'Relationship Explorer')}</div></div>
    <div class="navs">${item('people', 'people', 'People')}${item('audience', 'filter', 'Audience Explorer')}</div>
    <div style="margin-top:auto"><div class="navlabel">Browse</div>${item('orgs', 'org', 'Organizations')}${item('health', 'health', 'Data health')}</div>
    <div class="sidefoot"><span>${ICON.spark} Powered by Civis Analytics</span><span>${esc(C.org)}</span></div>`;
}
function renderTop(){
  const t = document.getElementById('top');
  if (S.view === 'people') { t.innerHTML = '<span class="crumb">Unified contact directory</span>'; return; }
  t.innerHTML = `<div class="gsearch">${ICON.search}<input type="text" id="gq" placeholder="Search people and organizations..."></div>`;
}

/* ---------- shared pieces ---------- */
function pager(total, page, act, size){
  size = size || PAGE; const pages = Math.max(1, Math.ceil(total / size));
  const a = total ? page * size + 1 : 0, b = Math.min(total, (page + 1) * size);
  return `<div class="pager"><span>${fmt(a)}–${fmt(b)} of ${fmt(total)}</span><span class="pg">
    <button class="btn" data-act="${act}" data-d="-1" ${page<=0?'disabled':''}>‹</button>Page ${page+1} of ${fmt(pages)}
    <button class="btn" data-act="${act}" data-d="1" ${page>=pages-1?'disabled':''}>›</button></span></div>`;
}
function relPills(p){
  return TAX.slice(1).map((t, i) => blank(p[t.col]) ? '' : `<span class="pill ${i===0?'blue':''}">${esc(p[t.col])}</span>`).join('');
}
function peopleTable(list, page, act, size){
  size = size || PAGE;
  const rows = list.slice(page * size, page * size + size).map(p => `<tr>
    <td><a data-act="person" data-id="${esc(p.contact_id)}">${esc(name(p))}</a><div class="sub">${esc(p.job_title||'')}</div></td>
    <td>${orgLink(p)}</td><td>${show(p[LVL.col])}</td><td>${relPills(p)}</td>
    <td>${blank(p.source_list_count) ? '' : esc(p.source_list_count)}</td>
    <td>${lastConv(p) ? fmtDate(lastConv(p)) : '<span class="small">None</span>'}</td>
    <td>${show(p.lifetime_giving_bucket)}</td></tr>`).join('');
  return `<table><thead><tr><th>Name</th><th>Organization</th><th>${esc(short(LVL.label))}</th><th>Relationships</th><th>Lists</th><th>Last conversation</th><th>Giving</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="7" class="small">No matching contacts.</td></tr>'}</tbody></table>${pager(list.length, page, act, size)}`;
}
function bars(list, col, act, total){
  const c = counts(list, col).slice(0, 25), max = total || 1;
  return `<div class="bars">${c.map(([k, n]) => `<button class="bar" data-act="${act}" data-col="${esc(col)}" data-v="${esc(k)}">
    <span class="lbl" title="${esc(k)}">${esc(k)}</span><span class="track"><span class="fill" style="width:${100*n/max}%"></span></span>
    <span class="num">${fmt(n)}<span>${pct(n, total)}</span></span></button>`).join('')}</div>`;
}

/* ---------- People (home + directory) ---------- */
function dirList(){
  const q = S.q.trim().toLowerCase();
  return P.filter(p => (!q || p.__s.includes(q))
    && TAX.every(t => !S.filt[t.col] || val(p, t.col) === S.filt[t.col])
    && (!S.giving || val(p, 'lifetime_giving_bucket') === S.giving)
    && (!S.keyOnly || (S.keyOnly === 'yes') === !!isKey(p))
    && (!S.special || S.special.ids.has(String(p.contact_id))))
    .sort((a, b) => name(a).localeCompare(name(b)));
}
function examples(){
  const score = p => 3*!!p.is_important_person + 2*!!p.is_important_role + Math.min(convs(p).length, 3) + (blank(p.job_title) ? 0 : 1);
  const seen = new Set(), out = [];
  [...P].sort((a, b) => score(b) - score(a) || name(a).localeCompare(name(b))).some(p => {
    const k = orgOf(p) || p.contact_id; if (seen.has(k)) return false; seen.add(k); out.push(p); return out.length === 3; });
  return out;
}
function viewPeople(){
  const tries = ORGS.slice(0, 4).map(o => `<a data-act="try" data-q="${esc(o.name)}">${esc(o.name)}</a>`).join(' · ');
  const ex = examples().map(p => `<button class="ex" data-act="person" data-id="${esc(p.contact_id)}"><span class="av">${esc(initials(p))}</span>
    <span><span class="nm">${esc(name(p))} →</span><span class="tt" style="display:block">${esc(p.job_title||'')}</span>
    <span class="mt">${esc([p.organization, blank(p[LVL.col]) ? null : p[LVL.col], p.team].filter(Boolean).join(' · '))}</span></span></button>`).join('');
  const t = TAX[S.distTax];
  const dirOpen = S.showDir || S.q || S.special || S.giving || S.keyOnly || TAX.some(t => S.filt[t.col]);
  const sel = (bind, label, opts, cur) => `<label><span class="eyebrow">${esc(label)}</span><select data-bind="${bind}">
    <option value="">Any</option>${opts.map(([k, n]) => `<option value="${esc(k)}" ${cur===k?'selected':''}>${esc(k)} (${fmt(n)})</option>`).join('')}</select></label>`;
  const filters = TAX.map(t => sel('filt:' + t.col, short(t.label), counts(P, t.col), S.filt[t.col] || '')).join('')
    + (has('lifetime_giving_bucket') ? sel('giving', 'Giving', counts(P, 'lifetime_giving_bucket'), S.giving) : '')
    + `<label><span class="eyebrow">Key person or role</span><select data-bind="keyOnly"><option value="">Any</option>
       <option value="yes" ${S.keyOnly==='yes'?'selected':''}>Yes</option><option value="no" ${S.keyOnly==='no'?'selected':''}>No</option></select></label>`;
  return `<div class="panel hero"><h1>Who are you looking for?</h1>
    <p class="lede">Search ${fmt(P.length)} contacts by name, organization, title, team or email. Everything we know about a person is in one place.</p>
    <div class="hsearch">${ICON.search}<input type="text" data-bind="q" value="${esc(S.q)}" placeholder="Search any contact by name, email, organization, title or team"></div>
    <div class="try">Try: ${tries}</div><div class="divider"></div>
    <div class="eyebrow">Explore example contacts</div><div class="examples">${ex}</div></div>
    <div class="panel"><div class="pbody"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:10px">
      <h2 class="serif">Who is in the directory</h2><div class="seg">${TAX.map((x, i) => `<button class="${i===S.distTax?'on':''}" data-act="dist" data-i="${i}">${esc(x.label)}</button>`).join('')}</div></div>
      <p class="note">Click a bar to see the people.</p>${bars(P, t.col, 'distpick', P.length)}</div></div>
    ${dirOpen ? `<div class="panel" id="dirpanel"><div class="phead" style="border:0;padding-bottom:4px"><div><h2 class="serif">Contact directory</h2>
      <div class="small" id="dircount"></div></div>${S.q || S.special || TAX.some(t => S.filt[t.col]) || S.giving || S.keyOnly ? '<button class="btn" data-act="clear">Clear filters</button>' : ''}</div>
      ${S.special ? `<div class="chip">Showing: ${esc(S.special.label)} <a data-act="unspecial">✕</a></div>` : ''}
      <div class="filters">${filters}</div><div id="dir"></div></div>`
    : `<div class="panel"><div class="phead" style="border:0"><div><div style="font-weight:600;color:var(--ink);font-size:15px">Browse the full directory</div>
      <div class="small">Search above, or list every contact with filters and sorting.</div></div><button class="btn" data-act="browse">Browse all ${fmt(P.length)} people</button></div></div>`}`;
}
function updDir(){
  const el = document.getElementById('dir'); if (!el) return;
  const list = dirList(); el.innerHTML = peopleTable(list, S.page, 'dpage');
  document.getElementById('dircount').textContent = `${fmt(list.length)} of ${fmt(P.length)} contacts`;
}

/* ---------- Person profile ---------- */
function viewPerson(){
  const p = byId.get(S.person); if (!p) return '<p>Contact not found.</p>';
  const cs = convs(p), o = ORGS.find(x => x.key === orgOf(p));
  const comp = ['email', 'job_title', 'organization', 'country', 'phone'].filter(has);
  const missing = comp.filter(c => blank(p[c]));
  const pills = TAX.map((t, i) => blank(p[t.col]) ? '' : `<span class="pill ${i<2?'blue':''}">${esc(p[t.col])}</span>`).join('')
    + (blank(p.source_list_count) ? '' : `<span class="pill">On ${esc(p.source_list_count)} list${p.source_list_count == 1 ? '' : 's'}</span>`);
  const flags = [p.is_important_person ? 'Key person' : '', p.is_important_role ? 'Key role' : ''].filter(Boolean).join(', ') || 'No';
  // Overview: deterministic sentences built from the record
  const ov = [], nm = esc(name(p));
  const title = blank(p.job_title) ? '' : joinList(p.job_title);
  const orgName = o ? withThe(tidyOrg(firstVal(o.name))) : '';
  ov.push(title ? `${nm} is ${esc(titleArticle(title))} ${esc(title)}${orgName ? ' at ' + esc(orgName) : ''}.`
    : orgName ? `${nm} works at ${esc(orgName)}; no job title is recorded.` : `${nm} has no job title or organization recorded.`);
  if (!blank(p.importance_reasons)) ov.push(`This contact is flagged as a key contact (${esc(splitVals(p.importance_reasons).map(lowerWord).join(', '))}).`);
  else if (isKey(p)) ov.push('This contact is flagged as a key contact.');
  if (!blank(p.source_list_count)) { const n = Number(p.source_list_count), teams = splitVals(p.team);
    const teamTxt = teams.length ? ` for the ${esc(joinList(p.team))} ${teams.length > 1 ? 'teams' : 'team'}`.replace(/ team team/i, ' team') : '';
    ov.push(`They appear on ${esc(p.source_list_count)} source list${n === 1 ? '' : 's'}${blank(p.list_owner) ? '' : ', maintained by ' + esc(joinList(p.list_owner))}${teamTxt}.`); }
  ov.push(givingText(p.lifetime_giving_bucket));
  const own = blank(p.unf_relationship_owner) ? '' : joinList(p.unf_relationship_owner);
  ov.push(!own ? 'No relationship owner is named.' : SYSTEM_OWNER.test(own) ? `This relationship is held by a system account (${esc(own)}), so no staff member is named.` : `${esc(own)} manages this relationship.`);
  if (cs.length) { const t = (cs[0].conversation_type || 'conversation').toLowerCase();
    const phrase = {coffee:'a coffee meeting', event:'a conversation at an event'}[t] || ((/^[aeiou]/.test(t) ? 'an ' : 'a ') + t);
    ov.push(`The last recorded conversation was ${esc(phrase)} on ${fmtDate(cs[0].conversation_date)}.`); }
  else ov.push('No conversations have been recorded yet.');
  const others = o ? o.people.filter(x => x !== p).sort((a, b) => isKey(b) - isKey(a) || name(a).localeCompare(name(b))) : [];
  const history = cs.map(c => `<div class="conv"><div class="h"><div><b style="color:var(--ink)">${fmtDate(c.conversation_date)}</b>
      <span class="small" style="margin-left:6px">${esc(c.conversation_type||'')}</span>${c.session ? '<span class="pill blue" style="margin-left:8px">Just now</span>' : ''}</div>
      <span class="small">${ICON.people.replace('<svg', '<svg width="12" height="12" style="vertical-align:-1px"')} ${esc(c.visibility || 'Team')}</span></div>
    <div style="margin:4px 0;color:var(--ink)">${esc(c.summary)}</div>
    ${blank(c.topics) ? '' : `<div class="small">${esc(String(c.topics).split(',').map(s => s.trim()).filter(Boolean).join(' · '))}</div>`}
    <div class="small">${esc([c.logged_by ? 'Logged by ' + c.logged_by : '', c.participants && c.participants !== c.logged_by ? 'With ' + c.participants : ''].filter(Boolean).join(' · '))}</div>
    ${blank(c.follow_up) ? '' : `<div class="small" style="margin-top:3px">Follow-up: ${esc(c.follow_up)}${c.follow_up_due ? ' · due ' + fmtDate(c.follow_up_due) : ''}${c.follow_up_owner ? ' · ' + esc(c.follow_up_owner) : ''}</div>`}</div>`).join('');
  const kv = (k, v, s) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div>${s ? `<div class="s">${s}</div>` : ''}</div>`;
  const dd = (k, v) => `<div><div class="k">${k}</div><div style="color:var(--ink)">${v}</div></div>`;
  return `<div class="crumbs"><button class="btn" data-act="back">← Back</button><a data-act="nav" data-v="people">People</a><span>/</span><span style="color:var(--ink)">${esc(name(p))}</span></div>
  <div class="panel profile"><div class="ptop"><span class="av big">${esc(initials(p))}</span><div>
    <div class="pname">${esc(name(p))}</div><div class="prow">${esc(p.job_title||'')}${blank(p.job_title) || blank(p.organization) ? '' : ' · '}${blank(p.organization) ? '' : orgLink(p)}</div>
    ${blank(p.email) ? '' : `<div class="pmail">✉ ${esc(p.email)}</div>`}${blank(p.phone) ? '' : `<div class="pmail">☏ ${esc(p.phone)}</div>`}
    <div style="margin-top:10px">${pills}</div></div>
    <div class="pside"><div><div class="k">Key contact</div><div class="v">${esc(flags)}</div></div>
      <div><div class="k">Recent touchpoints</div><div class="v">${blank(p.recent_touchpoints) ? '0' : esc(p.recent_touchpoints)}</div></div>
      <div><div class="k">Contact ID</div><div class="v mono">${esc(p.contact_id)}</div></div>
      <div><div class="k">Conversations</div><div class="v">${cs.length}</div></div></div></div>
    <div class="kpis">${kv('Source lists', blank(p.source_list_count) ? '0' : esc(p.source_list_count), 'Distinct lists merged into this record')}
      ${kv('Team', blank(p.team) ? NR : esc(p.team), blank(p.list_owner) ? '' : 'List owner: ' + esc(p.list_owner))}
      ${kv('Lifetime giving', blank(p.lifetime_giving_bucket) ? NR : esc(p.lifetime_giving_bucket))}
      ${kv('Last gift', blank(p.last_gift_date) ? NR : fmtDate(p.last_gift_date))}
      ${kv('Relationship owner', blank(p.unf_relationship_owner) ? '<span class="nr">None named</span>' : esc(p.unf_relationship_owner))}
      ${kv('Record completeness', `${comp.length - missing.length} of ${comp.length}`, missing.length ? 'Missing: ' + missing.map(nice).join(', ').toLowerCase() : 'Nothing missing')}</div></div>
  <div class="two"><div>
    <div class="panel"><div class="phead"><h2 class="serif">Overview</h2></div><div class="pbody"><p style="font-size:15px;color:var(--ink)">${ov.join(' ')}</p>
      <p class="small" style="margin-top:8px">Generated by deterministic rules from the underlying record. No inference about motivations, wealth or future behavior.</p></div></div>
    <div class="panel"><div class="phead"><h2 class="serif">${ICON.people.replace('<svg', '<svg width="15" height="15" style="vertical-align:-2px;margin-right:6px"')}Conversations</h2></div><div class="pbody">
      <p class="small" style="margin-bottom:10px">Write the note the way you would email it to your assistant: who was there, what you discussed, what comes next.</p>
      <div class="form"><textarea id="f_sum" placeholder="What happened with ${esc(first(p))}? Who was there, what you discussed, what comes next."></textarea>
        <div class="row"><input type="date" id="f_date" value="${C.today}"><select id="f_type">${C.conversation_types.map(t => `<option>${esc(t)}</option>`).join('')}</select>
          <input type="text" id="f_top" placeholder="Topics, comma separated" style="flex:1;min-width:150px"><input type="text" id="f_fu" placeholder="Follow-up (optional)" style="flex:1;min-width:150px"></div>
        <div><button class="btn primary" data-act="savelog">Save note</button></div></div>
      ${history || '<p class="small">No conversations logged yet.</p>'}</div></div>
    <div class="panel"><div class="phead"><h2 class="serif">Relationship and giving</h2></div><div class="pbody"><div class="dl2">
      ${dd('Named relationship owner', blank(p.unf_relationship_owner) ? '<span class="nr">None named</span>' : esc(p.unf_relationship_owner))}
      ${dd('List owner', show(p.list_owner))}${dd('Lifetime giving bucket', show(p.lifetime_giving_bucket))}${dd('Last gift date', blank(p.last_gift_date) ? NR : fmtDate(p.last_gift_date))}
      ${dd('Why they are important', show(p.importance_reasons))}${dd(esc(short(LVL.label)), show(p[LVL.col]))}</div>
      <p class="small" style="margin-top:14px">Giving is shown as a bucket, as supplied. "Not recorded" means the table has no giving information, which is not the same as zero.</p></div></div>
  </div><div>
    <div class="panel"><div class="phead"><h2 class="serif">⚠ Data quality</h2></div><div class="pbody">${missing.length ? 'Missing: ' + missing.map(nice).join(', ').toLowerCase() + '.' : 'No gaps in the core fields.'}
      ${p.is_shared_inbox ? '<div style="margin-top:6px">The email looks like a shared inbox.</div>' : ''}</div></div>
    ${o ? `<div class="panel"><div class="phead"><h2 class="serif">Others at ${esc(o.name)}</h2><a data-act="org" data-k="${esc(o.key)}">Organization page</a></div>
      <div class="pbody others">${others.slice(0, 8).map(x => `<div style="margin-bottom:6px"><a data-act="person" data-id="${esc(x.contact_id)}">${esc(name(x))}</a><div class="small">${esc(x.job_title||'')}</div></div>`).join('') || '<span class="small">Nobody else on record.</span>'}
      ${others.length > 8 ? `<div class="small" style="margin-top:6px">and ${others.length - 8} more</div>` : ''}</div></div>` : ''}
  </div></div>`;
}
function saveLog(){
  const g = id => document.getElementById(id).value.trim();
  if (!g('f_sum')) { toast('Add a short note first.'); return; }
  const id = S.person, list = CONV[id] = CONV[id] || [], fu = g('f_fu');
  list.push({conversation_id:'S' + Date.now(), contact_id:id, conversation_date:g('f_date') || C.today, conversation_type:g('f_type'),
    logged_by:C.current_user, participants:'', summary:g('f_sum'), topics:g('f_top'), follow_up:fu, follow_up_due:'',
    follow_up_owner:fu ? C.current_user : '', visibility:'Team', session:true});
  list.sort((a, b) => String(b.conversation_date||'').localeCompare(String(a.conversation_date||'')));
  render(); toast('Conversation saved');
}

/* ---------- Organization page ---------- */
function viewOrg(){
  const o = ORGS.find(x => x.key === S.org); if (!o) return '<p>Organization not found.</p>';
  const list = [...o.people].sort((a, b) => isKey(b) - isKey(a) || name(a).localeCompare(name(b)));
  const nconv = o.people.reduce((a, p) => a + convs(p).length, 0);
  const kv = (k, v) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div></div>`;
  return `<div class="crumbs"><button class="btn" data-act="back">← Back</button><a data-act="nav" data-v="orgs">Organizations</a><span>/</span><span style="color:var(--ink)">${esc(o.name)}</span></div>
    <div class="panel profile"><div class="pname">${esc(o.name)}</div><div class="prow">${o.types.length ? esc(o.types.slice(0, 2).join(', ')) : NR}</div>
      <div style="margin-top:8px">${o.teams.map(t => `<span class="pill">${esc(t)}</span>`).join('')}</div>
      <div class="kpis" style="grid-template-columns:repeat(4,1fr)">${kv('Contacts', fmt(o.people.length))}${kv('Key people', fmt(o.nkey))}${kv('With conversations', fmt(o.withConv))}${kv('Conversations logged', fmt(nconv))}</div></div>
    <div class="panel"><div class="phead"><h2 class="serif">People at ${esc(o.name)}</h2></div>${peopleTable(list, S.opage, 'opage')}</div>`;
}

/* ---------- Organizations list ---------- */
function orgList(){
  const q = okey(S.orgQ);
  return ORGS.filter(o => (!q || o.key.includes(q)) && (!S.orgType || o.types.includes(S.orgType)) && (!S.orgTwo || o.people.length >= 2));
}
function viewOrgs(){
  return `<h1 class="page">Organizations</h1><p class="lede">${fmt(ORGS.length)} organizations named in the contact data, grouped by the organization field as supplied. Capitalization and spacing are ignored; other spelling variants are not merged, so some institutions appear more than once.</p>
    <div class="panel"><div class="filters" style="display:flex;align-items:center;flex-wrap:wrap">
      <span class="eyebrow">Organization name</span><input type="text" data-bind="orgQ" value="${esc(S.orgQ)}" placeholder="Filter by name" style="width:240px">
      ${ORGTYPE ? `<span class="eyebrow">${esc(nice(ORGTYPE))}</span><select data-bind="orgType"><option value="">Any</option>${counts(P, ORGTYPE).filter(x => x[0] !== 'Not recorded').map(([k]) => `<option ${S.orgType===k?'selected':''}>${esc(k)}</option>`).join('')}</select>` : ''}
      <label class="chk"><input type="checkbox" data-bind="orgTwo" ${S.orgTwo?'checked':''}> Two or more contacts</label><span class="small" id="orgcount"></span></div>
      <div id="orgtable"></div></div>`;
}
function updOrgs(){
  const el = document.getElementById('orgtable'); if (!el) return;
  const list = orgList(), size = 20;
  document.getElementById('orgcount').textContent = `${fmt(list.length)} organizations`;
  el.innerHTML = `<table><thead><tr><th>Organization</th><th>${ORGTYPE ? esc(nice(ORGTYPE)) : 'Type'}</th><th>Contacts</th><th>Key people</th><th>With conversations</th><th>Teams</th></tr></thead><tbody>
    ${list.slice(S.orgPage * size, S.orgPage * size + size).map(o => `<tr><td><a data-act="org" data-k="${esc(o.key)}">${esc(o.name)}</a></td>
      <td>${o.types.length ? esc(o.types.slice(0, 2).join(', ')) : NR}</td><td>${o.people.length}</td><td>${o.nkey}</td><td>${o.withConv} of ${o.people.length}</td>
      <td>${o.teams.slice(0, 3).map(t => `<span class="pill">${esc(t)}</span>`).join('')}</td></tr>`).join('') || '<tr><td colspan="6" class="small">No matching organizations.</td></tr>'}
    </tbody></table>${pager(list.length, S.orgPage, 'orgpage', size)}`;
}

/* ---------- Audience Explorer ---------- */
function audList(){
  return P.filter(p => {
    for (const t of TAX) { const s = S.aud[t.col]; if (s && s.size && !s.has(val(p, t.col))) return false; }
    if (S.audImp && !isKey(p)) return false;
    if (S.audNoShared && p.is_shared_inbox) return false;
    if (S.audConv !== 'any') { const d = daysAgo(lastConv(p));
      if (S.audConv === 'none' && d !== null) return false;
      if (S.audConv === 'stale' && d !== null && d <= 365) return false;
      if (!['none', 'stale'].includes(S.audConv) && (d === null || d > Number(S.audConv))) return false; }
    return true;
  }).sort((a, b) => isKey(b) - isKey(a) || name(a).localeCompare(name(b)));
}
function presets(){
  const out = [{label:'Key people', set:{audImp:true}}, {label:'Key people with no conversation in a year', set:{audImp:true, audConv:'stale'}}];
  const t0 = counts(P, LVL.col).filter(x => x[0] !== 'Not recorded');
  if (t0.length) out.push({label:`${t0[0][0]} contacts`, set:{aud:{[LVL.col]:new Set([t0[0][0]])}}});
  if (TAX[1]) { const t1 = counts(P, TAX[1].col).filter(x => x[0] !== 'Not recorded'); if (t1.length) out.push({label:`${t1[0][0]}, talked to in 90 days`, set:{aud:{[TAX[1].col]:new Set([t1[0][0]])}, audConv:'90'}}); }
  out.push({label:'Never contacted', set:{audConv:'none'}});
  return out;
}
const PRESETS = presets();
function viewAudience(){
  const fields = TAX.map(t => { const c = counts(P, t.col).slice(0, 16), s = S.aud[t.col] || new Set();
    return `<div class="fld"><span style="color:var(--ink);font-weight:500">${esc(short(t.label))} is any of</span><div class="togg">${c.map(([k, n]) =>
      `<button class="${s.has(k)?'on':''}" data-act="audv" data-col="${esc(t.col)}" data-v="${esc(k)}">${esc(k)} <span style="opacity:.7">${fmt(n)}</span></button>`).join('')}</div></div>`; }).join('');
  return `<h1 class="page">Audience Explorer</h1><p class="lede">Combine filters across everything in the directory: ${esc(TAX.map(t => short(t.label).toLowerCase()).join(', '))}, owners and conversation history. Counts are distinct contacts, calculated live. This prototype never contacts anyone.</p>
    <div class="panel"><div class="pbody" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><span class="eyebrow">Example audiences</span>
      ${PRESETS.map((x, i) => `<button class="btn" data-act="preset" data-i="${i}">${esc(x.label)}</button>`).join('')}</div></div>
    <div class="panel"><div class="phead" style="border:0;padding-bottom:0"><span class="eyebrow">Audience definition · values inside a field are combined with OR, fields with AND</span><button class="btn" data-act="audreset">Reset</button></div>
      <div class="pbody"><div class="cond"><div style="font-weight:600;color:var(--ink);margin-bottom:6px">Match all of</div>${fields}
        <div class="fld"><span style="color:var(--ink);font-weight:500">Last conversation</span><div><select data-bind="audConv">
          <option value="any">Any time or never</option><option value="90">Within 90 days</option><option value="180">Within 180 days</option><option value="365">Within a year</option>
          <option value="stale">Not in the last year</option><option value="none">No conversation logged</option></select></div></div>
        <div class="fld"><span></span><div style="display:flex;gap:18px"><label class="chk"><input type="checkbox" data-bind="audImp" ${S.audImp?'checked':''}> Key people or roles only</label>
          <label class="chk"><input type="checkbox" data-bind="audNoShared" ${S.audNoShared?'checked':''}> Exclude shared inboxes</label></div></div></div></div></div>
    <div id="audres"></div>`;
}
function updAudience(){
  const el = document.getElementById('audres'); if (!el) return;
  const list = audList(), n = list.length, any = TAX.some(t => S.aud[t.col] && S.aud[t.col].size) || S.audImp || S.audConv !== 'any';
  const withEmail = list.filter(p => !blank(p.email)).length, key = list.filter(isKey).length;
  const noOwner = list.filter(p => blank(p.unf_relationship_owner)).length, withConv = list.filter(p => convs(p).length).length;
  const mini = (title, c) => `<div class="eyebrow sect">${esc(title)}</div>${c.map(([k, v]) => { const m = Math.max(...c.map(x => x[1]), 1);
    return `<div class="mini"><span>${esc(k)}</span><span class="track"><span class="fill" style="width:${100*v/m}%"></span></span><span class="num" style="text-align:right">${fmt(v)}</span></div>`; }).join('')}`;
  const orgs = (() => { const m = new Map(); list.forEach(p => { if (!blank(p.organization)) { const o = ORGS.find(x => x.key === orgOf(p)); m.set(o.name, (m.get(o.name)||0) + 1); } });
    return [...m.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6); })();
  const emails = list.map(p => (p.email||'').trim().toLowerCase()).filter(Boolean);
  const dupe = emails.length - new Set(emails).size;
  const cols = ['Name', 'Organization', short(LVL.label), TAX[1] ? short(TAX[1].label) : null, 'Lists', 'Giving'].filter(Boolean);
  const size = 12;
  const rows = list.slice(S.audPage * size, S.audPage * size + size).map(p => `<tr><td><a data-act="person" data-id="${esc(p.contact_id)}">${esc(name(p))}</a><div class="sub" style="max-width:230px">${esc(p.job_title||'')}</div></td>
    <td>${orgLink(p)}</td><td>${show(p[LVL.col])}</td>${TAX[1] ? `<td>${show(p[TAX[1].col])}</td>` : ''}<td>${blank(p.source_list_count) ? '' : esc(p.source_list_count)}</td><td>${show(p.lifetime_giving_bucket)}</td></tr>`).join('');
  el.innerHTML = `<div class="panel"><div class="pbody" style="display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap">
      <div><div class="eyebrow">Matching audience</div><div class="big">${fmt(n)}</div><div>unique contacts${any ? ` (${pct(n, P.length)} of everyone)` : ' (no filters: everyone)'}</div></div>
      <div style="display:flex;gap:8px"><button class="btn primary" data-act="csv">⤓ Download CSV</button><button class="btn" data-act="copy">⧉ Copy CSV</button></div></div></div>
    <div class="two"><div class="panel"><div class="phead"><h2 class="serif">People in this audience</h2></div><div style="padding:0 16px">
      <table><thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${rows || `<tr><td colspan="${cols.length}" class="small">Nobody matches.</td></tr>`}</tbody></table></div>
      ${pager(n, S.audPage, 'apage', size)}</div>
    <div><div class="panel"><div class="phead"><h2 class="serif">Audience characteristics</h2></div><div class="pbody">
      <div class="stats"><div><div class="eyebrow">Key people</div><div class="v">${fmt(key)}</div></div><div><div class="eyebrow">Reachable by email</div><div class="v">${fmt(withEmail)}</div></div>
        <div><div class="eyebrow">No named owner</div><div class="v">${fmt(noOwner)}</div></div><div><div class="eyebrow">With conversations</div><div class="v">${fmt(withConv)}</div></div></div>
      ${TAX.map(t => mini(short(t.label), counts(list, t.col).slice(0, 6))).join('')}${orgs.length ? mini('Top organizations', orgs) : ''}</div></div>
    <div class="panel"><div class="phead"><h2 class="serif">Data coverage for this audience</h2></div><div class="pbody" style="display:grid;gap:8px;color:var(--ink)">
      <div>${fmt(n - withEmail)} have no email address${list.filter(p => p.is_shared_inbox).length ? ` and ${fmt(list.filter(p => p.is_shared_inbox).length)} use a shared inbox` : ''}</div>
      <div>${fmt(dupe)} share an email with another record (possible duplicates)</div>
      ${has('lifetime_giving_bucket') ? `<div>${fmt(list.filter(p => blank(p.lifetime_giving_bucket)).length)} have giving not recorded, so they are not confirmed non-donors</div>` : ''}
      <div class="small">Filters on a value never match people whose value is not recorded.</div></div></div></div></div>`;
  const sel = document.querySelector('[data-bind=audConv]'); if (sel) sel.value = S.audConv;
}
function csvOf(list){
  const cols = ['contact_id', 'full_name', 'email', 'job_title', 'organization', ...TAX.map(t => t.col), 'lifetime_giving_bucket', 'unf_relationship_owner'].filter((c, i, a) => a.indexOf(c) === i);
  const q = v => { v = v == null ? '' : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
  return [cols.join(','), ...list.map(p => cols.map(c => q(c === 'full_name' ? name(p) : p[c])).join(','))].join('\n');
}

/* ---------- Data health ---------- */
const REVIEW = (() => {
  const emails = new Map(); P.forEach(p => { const e = (p.email||'').trim().toLowerCase(); if (e) { if (!emails.has(e)) emails.set(e, []); emails.get(e).push(p); } });
  const dupGroups = [...emails.entries()].filter(x => x[1].length > 1).sort((a, b) => b[1].length - a[1].length);
  const nameOrg = new Map(); P.forEach(p => { const k = okey(name(p)) + '|' + okey(p.organization); nameOrg.set(k, (nameOrg.get(k)||0) + 1); });
  const rows = [
    ['Key people with no named owner', p => isKey(p) && blank(p.unf_relationship_owner)],
    ['Key people with no conversation in the last year', p => isKey(p) && (daysAgo(lastConv(p)) === null || daysAgo(lastConv(p)) > 365)],
    ['No conversation ever logged', p => !convs(p).length],
    ['No named relationship owner', p => blank(p.unf_relationship_owner)],
    ['No email address', p => blank(p.email)],
    ['Shared inboxes', p => !!p.is_shared_inbox],
    ['Share an email with another record', p => !blank(p.email) && emails.get(p.email.trim().toLowerCase()).length > 1],
    ['Same name and organization as another record', p => !blank(p.organization) && nameOrg.get(okey(name(p)) + '|' + okey(p.organization)) > 1],
    ['No organization recorded', p => blank(p.organization)],
  ].map(([label, f]) => { const ids = new Set(P.filter(f).map(p => String(p.contact_id))); return {label, ids}; });
  return {rows, dupGroups};
})();
function viewHealth(){
  const n = P.length;
  const fields = C.columns.filter(c => !['contact_id', 'record_id', 'is_important_person', 'is_important_role', 'is_shared_inbox', 'full_name', 'first_name', 'last_name'].includes(c));
  const comp = [['Full name', P.filter(p => name(p) !== '(no name)').length], ...fields.map(c => [nice(c), P.filter(p => !blank(p[c])).length])];
  const teamRows = has('team') ? counts(P, 'team').filter(x => x[0] !== 'Not recorded').map(([t]) => { const ps = P.filter(p => p.team === t);
    return {t, n:ps.length, owner:ps.filter(p => !blank(p.unf_relationship_owner)).length, key:ps.filter(isKey).length, conv:ps.filter(p => convs(p).length).length}; }) : [];
  return `<h1 class="page">Data health</h1><p class="lede">What the contact table can and cannot support today. Missing values are shown as not recorded, never as zero. Click a row to see the people.</p>
  <div class="two even"><div class="panel"><div class="phead"><h2 class="serif">Field completeness</h2></div><div class="pbody">
    ${comp.map(([l, k]) => `<div class="hb"><span>${esc(l)}</span><span class="track"><span class="fill" style="width:${100*k/n}%"></span></span><span class="num">${fmt(k)}<span>${pct(k, n)}</span></span></div>`).join('')}</div></div>
  <div class="panel"><div class="phead"><h2 class="serif">Things to review</h2></div><div class="pbody">
    ${REVIEW.rows.map((r, i) => `<button class="review" data-act="review" data-i="${i}"><span>${esc(r.label)}</span><span class="num">${fmt(r.ids.size)}<span>${pct(r.ids.size, n)}</span></span></button>`).join('')}</div></div></div>
  ${teamRows.length ? `<div class="panel"><div class="phead"><h2 class="serif">Coverage by team</h2></div><div style="padding:0 16px 8px"><table><thead><tr><th>Team</th><th>Contacts</th><th>With a named owner</th><th>Key people</th><th>With conversations</th></tr></thead><tbody>
    ${teamRows.map(r => `<tr><td><a data-act="team" data-v="${esc(r.t)}">${esc(r.t)}</a></td><td>${fmt(r.n)}</td><td>${fmt(r.owner)} (${pct(r.owner, r.n)})</td><td>${fmt(r.key)}</td><td>${fmt(r.conv)} (${pct(r.conv, r.n)})</td></tr>`).join('')}</tbody></table></div></div>` : ''}
  <div class="panel"><div class="phead"><h2 class="serif">Possible duplicates (${fmt(REVIEW.dupGroups.length)} groups)</h2></div><div style="padding:0 16px 8px">
    <p class="small" style="margin:10px 0">Records that share an email address. Names and titles often differ slightly, so each group needs a person to confirm.</p>
    ${REVIEW.dupGroups.length ? `<table><thead><tr><th>Email</th><th>Records</th><th>Names recorded</th></tr></thead><tbody>${REVIEW.dupGroups.slice(0, 50).map(([e, ps]) => `<tr><td class="mono">${esc(e)}</td><td>${ps.length}</td>
      <td>${ps.map(p => `<a data-act="person" data-id="${esc(p.contact_id)}">${esc(name(p))}</a>`).join(' · ')}</td></tr>`).join('')}</tbody></table>` : '<p class="small">None found.</p>'}</div></div>`;
}

/* ---------- render + events ---------- */
function render(){
  renderSide(); renderTop();
  const m = document.getElementById('main');
  if (S.view === 'people') { m.innerHTML = viewPeople(); updDir(); }
  else if (S.view === 'person') m.innerHTML = viewPerson();
  else if (S.view === 'org') m.innerHTML = viewOrg();
  else if (S.view === 'orgs') { m.innerHTML = viewOrgs(); updOrgs(); }
  else if (S.view === 'audience') { m.innerHTML = viewAudience(); updAudience(); }
  else m.innerHTML = viewHealth();
}
function toDir(extra){ Object.assign(S, {q:'', filt:{}, giving:'', keyOnly:'', special:null, page:0, showDir:true}, extra); go('people');
  setTimeout(() => { const d = document.getElementById('dirpanel'); if (d) d.scrollIntoView({behavior:'smooth'}); }, 30); }
document.addEventListener('click', e => {
  const a = e.target.closest('[data-act]'); if (!a) return;
  const act = a.dataset.act, d = +a.dataset.d || 0;
  if (act === 'nav') { go(a.dataset.v, {person:null, org:null}); }
  else if (act === 'person') go('person', {person:String(a.dataset.id)});
  else if (act === 'org') go('org', {org:a.dataset.k, opage:0});
  else if (act === 'back') back();
  else if (act === 'try') { S.q = a.dataset.q; S.page = 0; S.showDir = true; render(); }
  else if (act === 'browse') { S.showDir = true; render(); }
  else if (act === 'clear') { Object.assign(S, {q:'', filt:{}, giving:'', keyOnly:'', special:null, page:0}); render(); }
  else if (act === 'unspecial') { S.special = null; S.page = 0; render(); }
  else if (act === 'dist') { S.distTax = +a.dataset.i; render(); }
  else if (act === 'distpick') { S.filt = {[a.dataset.col]:a.dataset.v}; S.page = 0; S.showDir = true; render();
    document.getElementById('dirpanel').scrollIntoView({behavior:'smooth'}); }
  else if (act === 'dpage') { S.page += d; updDir(); }
  else if (act === 'opage') { S.opage += d; render(); }
  else if (act === 'orgpage') { S.orgPage += d; updOrgs(); }
  else if (act === 'apage') { S.audPage += d; updAudience(); }
  else if (act === 'audv') { const c = a.dataset.col, s = S.aud[c] = S.aud[c] || new Set(); s.has(a.dataset.v) ? s.delete(a.dataset.v) : s.add(a.dataset.v); S.audPage = 0; a.classList.toggle('on'); updAudience(); }
  else if (act === 'audreset') { Object.assign(S, {aud:{}, audImp:false, audNoShared:true, audConv:'any', audPage:0}); render(); }
  else if (act === 'preset') { Object.assign(S, {aud:{}, audImp:false, audNoShared:true, audConv:'any', audPage:0}, PRESETS[+a.dataset.i].set);
    S.aud = Object.fromEntries(Object.entries(S.aud).map(([k, v]) => [k, new Set(v)])); render(); }
  else if (act === 'review') { const r = REVIEW.rows[+a.dataset.i]; toDir({special:{label:r.label, ids:r.ids}}); }
  else if (act === 'team') { const t = a.dataset.v; toDir({special:{label:'Team: ' + t, ids:new Set(P.filter(p => p.team === t).map(p => String(p.contact_id)))}}); }
  else if (act === 'savelog') saveLog();
  else if (act === 'csv') { const a2 = document.createElement('a'); a2.href = URL.createObjectURL(new Blob([csvOf(audList())], {type:'text/csv'}));
    a2.download = C.file_slug + '-audience.csv'; document.body.appendChild(a2); a2.click(); a2.remove(); toast('Download started'); }
  else if (act === 'copy') { (navigator.clipboard ? navigator.clipboard.writeText(csvOf(audList())) : Promise.reject()).then(() => toast('CSV copied'), () => toast('Copy was blocked by the browser. Use Download CSV instead.')); }
});
document.addEventListener('input', e => {
  const b = e.target.dataset && e.target.dataset.bind; if (!b) return;
  const v = e.target.type === 'checkbox' ? e.target.checked : e.target.value;
  if (b === 'q') { S.q = v; S.page = 0;
    if (document.getElementById('dir')) updDir(); else { render(); const el = document.querySelector('[data-bind=q]'); el.focus(); el.setSelectionRange(v.length, v.length); } }
  else if (b.startsWith('filt:')) { S.filt[b.slice(5)] = v; S.page = 0; updDir(); }
  else if (b === 'giving' || b === 'keyOnly') { S[b] = v; S.page = 0; updDir(); }
  else if (b === 'orgQ' || b === 'orgType' || b === 'orgTwo') { S[b] = v; S.orgPage = 0; updOrgs(); }
  else if (['audImp', 'audNoShared', 'audConv'].includes(b)) { S[b] = v; S.audPage = 0; updAudience(); }
});
document.addEventListener('keydown', e => {
  if (e.target.id === 'gq' && e.key === 'Enter') { const q = e.target.value.trim(); toDir({q}); }
});
render();
})();
"""

REPORT_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{app_title}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Source+Serif+4:wght@500;600&display=swap" rel="stylesheet">
  <style>{styles_css}</style>
</head>
<body>
  <div class="app">
    <aside id="side"></aside>
    <div class="col"><div class="top" id="top"></div><main id="main"></main></div>
  </div>
  <div id="toast"></div>
  <script type="text/plain" id="app-data">{data_b64}</script>
  <script>{app_js}</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------


def get_param(name: str, default=None):
    """Read a script parameter from the environment; blank counts as unset."""
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def get_bool(name: str, default: bool = False) -> bool:
    """Read a true/false parameter. Civis passes booleans as 'True'/'False'."""
    value = get_param(name)
    return default if value is None else value.lower() in ("true", "t", "1", "yes", "y")


def check_table_name(table: str) -> str:
    """Only allow plain schema.table names, since they go straight into SQL."""
    if not table or not TABLE_NAME_RE.match(table):
        raise ValueError(f"Expected a table name like schema.table, got {table!r}")
    return table


def load_contacts(contact_table: str, db_name: str, taxonomy: dict, csv_path: str | None,
                  require_job_title: bool = True) -> pd.DataFrame:
    """Rows of the contact table, keeping the columns the app displays plus
    every taxonomy column. When require_job_title is true (the default, which
    matches the original app), contacts whose job_title is missing or blank
    are dropped. No other filtering, dedup or aggregation happens: one
    remaining row is one contact in the app. Columns the table doesn't have
    are added as blanks so the app still renders."""
    if csv_path:
        df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    else:
        sql = f"SELECT * FROM {check_table_name(contact_table)}"
        df = civis.io.read_civis_sql(sql, database=db_name, use_pandas=True)
    keep = list(dict.fromkeys(CONTACT_COLUMNS + list(taxonomy)))
    missing = [c for c in keep if c not in df.columns]
    if "contact_id" in missing:
        raise ValueError("The contact table needs a contact_id column.")
    for c in missing:
        df[c] = None
    if missing:
        print(f"Note: contact table has no {', '.join(missing)}; shown as blank.")
    df = df[keep].copy()
    if require_job_title:
        has_title = df["job_title"].map(lambda v: txt(v) != "")
        print(f"Keeping {int(has_title.sum()):,} of {len(df):,} contacts that have a job title.")
        df = df[has_title].copy()
    df["contact_id"] = df["contact_id"].astype(str)
    for c in BOOL_COLUMNS:
        df[c] = df[c].map(lambda v: str(v).strip().lower() in ("true", "t", "1", "yes", "y"))
    return df


def txt(v) -> str:
    """Value as a stripped string, with None/NaN as ''."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return ""
    return str(v).strip()


def generate_conversations(contacts: pd.DataFrame, share: float, seed: int, today: dt.date) -> pd.DataFrame:
    """Synthetic conversation history for demo use.

    Picks round(share x number of contacts) contacts without replacement,
    weighted so key people are 3x and key roles 2x as likely to be picked as
    everyone else (weight = 1 + 2*is_important_person + 1*is_important_role).
    Each picked contact gets 1-4 conversations (45/30/17/8% chance) on random
    dates within the last 540 days. The logger is the contact's
    unf_relationship_owner when set, otherwise a random owner from the table
    (or a placeholder staff name if the column is empty). About 60% get a
    follow-up due 7-30 days after the conversation. The same seed and input
    always give the same output."""
    rng = np.random.default_rng(seed)
    n_total = len(contacts)
    n_pick = int(round(share * n_total))
    if n_pick == 0:
        return pd.DataFrame(columns=["conversation_id", "contact_id"])
    w = 1 + 2 * contacts["is_important_person"].astype(int) + contacts["is_important_role"].astype(int)
    picked = rng.choice(n_total, size=min(n_pick, n_total), replace=False, p=(w / w.sum()).to_numpy())

    owners = sorted({o for o in contacts["unf_relationship_owner"].dropna().astype(str) if o.strip()})
    staff = owners or FALLBACK_STAFF
    generated_at = dt.datetime.now().isoformat(timespec="seconds")
    rows = []
    for i in sorted(picked):
        c = {k: txt(v) for k, v in contacts.iloc[i].items()}
        first = c["first_name"] or c["full_name"].split(" ")[0] or "They"
        org = c["organization"] or "their organization"
        title = c["job_title"] or "contact"
        owner = c["unf_relationship_owner"] or str(rng.choice(staff))
        k = rng.choice([1, 2, 3, 4], p=[0.45, 0.30, 0.17, 0.08])
        for _ in range(k):
            day = today - dt.timedelta(days=int(rng.integers(0, HISTORY_DAYS)))
            topics = [str(t) for t in rng.choice(TOPICS, size=int(rng.integers(1, 4)), replace=False)]
            t1, t2 = topics[0].lower(), (topics[1] if len(topics) > 1 else str(rng.choice(TOPICS))).lower()
            participants = [owner] + ([str(rng.choice(staff))] if rng.random() < 0.3 else [])
            has_fu = rng.random() < 0.6
            rows.append({
                "contact_id": c["contact_id"],
                "conversation_date": day.isoformat(),
                "conversation_type": str(rng.choice(CONVERSATION_TYPES, p=CONVERSATION_TYPE_WEIGHTS)),
                "logged_by": owner,
                "participants": ", ".join(dict.fromkeys(participants)),
                "summary": str(rng.choice(SUMMARY_TEMPLATES)).format(logger=owner, first=first, org=org, title=title, t1=t1, t2=t2),
                "topics": ", ".join(topics),
                "follow_up": str(rng.choice(FOLLOW_UP_TEMPLATES)).format(t1=t1) if has_fu else "",
                "follow_up_due": (day + dt.timedelta(days=int(rng.integers(7, 31)))).isoformat() if has_fu else "",
                "follow_up_owner": owner if has_fu else "",
                "visibility": str(rng.choice(VISIBILITY, p=VISIBILITY_WEIGHTS)),
                "is_synthetic": True,
                "generated_at": generated_at,
            })
    df = pd.DataFrame(rows)
    df.insert(0, "conversation_id", [
        "C" + hashlib.md5(f"{seed}|{r.contact_id}|{j}".encode()).hexdigest()[:10]
        for j, r in enumerate(df.itertuples())
    ])
    return df


def save_conversations(conversations: pd.DataFrame, table: str, db_name: str, csv_path: str | None) -> None:
    """Replace the conversation table with the generated history (existing
    rows are dropped, so re-running with a new seed gives a fresh set)."""
    if csv_path:
        conversations.to_csv(csv_path, index=False)
        print(f"Wrote {len(conversations)} conversations to {csv_path}")
        return
    civis.io.dataframe_to_civis(
        conversations, database=db_name, table=check_table_name(table), existing_table_rows="drop"
    ).result()
    print(f"Wrote {len(conversations)} conversations to {table}")


def load_conversations(table: str, db_name: str, csv_path: str | None) -> pd.DataFrame:
    """All rows of the conversation table, as written by save_conversations()."""
    if csv_path:
        return pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    sql = f"SELECT * FROM {check_table_name(table)}"
    return civis.io.read_civis_sql(sql, database=db_name, use_pandas=True)


def to_records(df: pd.DataFrame) -> list[dict]:
    """DataFrame -> list of JSON-safe dicts (blanks and NaN become None,
    dates become YYYY-MM-DD strings, numpy types become plain Python)."""
    out = []
    for rec in df.to_dict(orient="records"):
        clean = {}
        for k, v in rec.items():
            if v is None or (isinstance(v, float) and np.isnan(v)) or v is pd.NaT or (isinstance(v, str) and v.strip() == ""):
                v = None
            elif isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
                v = v.strftime("%Y-%m-%d")
            elif isinstance(v, np.generic):
                v = v.item()
            clean[k] = v
        out.append(clean)
    return out


def build_payload(contacts: pd.DataFrame, conversations: pd.DataFrame, config: dict) -> dict:
    """The data embedded in the page: config, one record per contact, and
    conversations grouped by contact_id (newest first). Conversations whose
    contact_id isn't in the contact table are dropped and counted."""
    ids = set(contacts["contact_id"])
    conv = conversations.copy()
    conv["contact_id"] = conv["contact_id"].astype(str)
    orphan = int((~conv["contact_id"].isin(ids)).sum())
    if orphan:
        print(f"Note: {orphan} conversations reference contacts not in the contact table; skipped.")
    conv = conv[conv["contact_id"].isin(ids)].sort_values("conversation_date", ascending=False)
    grouped: dict[str, list] = {}
    for rec in to_records(conv):
        grouped.setdefault(rec["contact_id"], []).append(rec)
    return {"config": config, "people": to_records(contacts), "conversations": grouped}


def render_html(payload: dict) -> str:
    """Fill the page template. The data is gzipped and base64 encoded
    (the browser unpacks it on load) so the page stays well under the
    Civis reports size limit; base64 also can't break out of the tag."""
    cfg = payload["config"]
    raw = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    data_b64 = base64.b64encode(gzip.compress(raw, compresslevel=9)).decode("ascii")
    print(f"Embedded data: {len(raw) / 1e6:.1f} MB raw, {len(data_b64) / 1e6:.2f} MB compressed.")
    esc = lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return REPORT_TEMPLATE.format(
        app_title=esc(cfg["title"]),
        styles_css=STYLES_CSS,
        data_b64=data_b64,
        app_js=APP_JS,
    )


def as_dict(obj) -> dict:
    """civis Response -> plain dict with the API's own camelCase keys.
    (dict() doesn't work on civis Response objects.)"""
    if obj is None:
        return {}
    if hasattr(obj, "json"):
        return obj.json(snake_case=False)
    return dict(obj)


def get_script(client, job_id: int):
    """Return ("python3", script) for a plain Python Script, or
    ("custom", script) for a script created from a template."""
    try:
        return "python3", client.scripts.get_python3(job_id)
    except civis.base.CivisAPIError:
        return "custom", client.scripts.get_custom(job_id)


def save_report_id(client, job_id: int, report_id: int) -> None:
    """Store the new report's id in this script's REPORT_ID parameter so the
    next run updates the same report. Existing parameter values are kept
    (the whole arguments object is sent back with REPORT_ID added). For a
    plain Python Script the REPORT_ID parameter is declared if missing; a
    template-based script can only use REPORT_ID if the template declares
    it. Never raises: if saving fails, it prints how to set it by hand."""
    try:
        kind, script = get_script(client, job_id)
        params = [as_dict(p) for p in (script.params or [])]
        has_param = any(p.get("name") == "REPORT_ID" for p in params)
        args = as_dict(script.arguments)
        args["REPORT_ID"] = report_id
        if kind == "python3":
            if not has_param:
                client.scripts.patch_python3(
                    id=job_id,
                    params=params + [{"name": "REPORT_ID", "type": "integer", "required": False}],
                )
            client.scripts.patch_python3(id=job_id, arguments=args)
        else:
            if not has_param:
                raise ValueError("the template has no REPORT_ID parameter")
            client.scripts.patch_custom(id=job_id, arguments=args)
        print(f"Saved REPORT_ID={report_id}; later runs will update this report.")
    except Exception as e:  # publishing already succeeded; don't fail the run
        print(f"Could not save REPORT_ID automatically ({e}). To update this report on "
              f"later runs instead of creating new ones, add an optional integer parameter "
              f"REPORT_ID and set it to {report_id}.")


def attach_output(client, job_id: int, run_id: int, report_id: int) -> None:
    """Link the report to this run's outputs (nice to have; never fails the run)."""
    for method in ("post_python3_runs_outputs", "post_custom_runs_outputs"):
        try:
            getattr(client.scripts, method)(job_id, run_id, "Report", report_id)
            return
        except Exception:
            continue
    print("Note: couldn't attach the report to this run's outputs.")


def publish_report(html: str, report_name: str, report_desc: str, local_filename: str) -> None:
    """Inside a Civis job (CIVIS_JOB_ID set): update the report in REPORT_ID,
    or create one and save its id to REPORT_ID. Otherwise write the HTML to
    a local file."""
    print(f"Report HTML size: {len(html.encode('utf-8')) / 1e6:.2f} MB")
    job_id = os.environ.get("CIVIS_JOB_ID")
    if not job_id:
        with open(local_filename, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"Done. Written to {local_filename}")
        return
    client = civis.APIClient()
    job_id, run_id = int(job_id), int(os.environ["CIVIS_RUN_ID"])
    existing_id = get_param("REPORT_ID")
    if existing_id:
        print(f"Updating existing Civis report {existing_id}...")
        report = client.reports.patch(id=int(existing_id), name=report_name, code_body=html)
    else:
        print("Creating new Civis report...")
        report = client.reports.post(name=report_name, description=report_desc, code_body=html)
        print(f"Created report {report.id}.")
        save_report_id(client, job_id, int(report.id))
    attach_output(client, job_id, run_id, int(report.id))
    print(f"Done. Report: https://platform.civisanalytics.com/spa/#/reports/{report.id}")


def main() -> None:
    contacts_csv = get_param("CONTACTS_CSV")
    conversations_csv = get_param("CONVERSATIONS_CSV", "conversations.csv") if contacts_csv else None
    db_name = get_param("DB_NAME")
    contact_table = get_param("CONTACT_TABLE")
    conversation_table = get_param("CONVERSATION_TABLE")
    org_name = get_param("ORG_NAME", "Demo Organization")
    app_title = get_param("APP_TITLE", f"{org_name} 360 · Relationship Explorer")
    taxonomy = json.loads(get_param("TAXONOMY_COLUMNS", json.dumps(DEFAULT_TAXONOMY)))
    require_job_title = get_bool("REQUIRE_JOB_TITLE", True)
    skip_generation = get_bool("SKIP_CONVERSATION_GENERATION", False)
    share = float(get_param("CONVERSATION_SHARE", "0.15"))
    seed = int(get_param("RANDOM_SEED", "42"))
    today = dt.date.today()

    if not contacts_csv:
        if civis is None:
            raise ImportError("The civis package is required when not using CONTACTS_CSV.")
        for name, value in [("DB_NAME", db_name), ("CONTACT_TABLE", contact_table), ("CONVERSATION_TABLE", conversation_table)]:
            if not value:
                raise ValueError(f"{name} is required.")
    if not isinstance(taxonomy, dict) or not taxonomy:
        raise ValueError('TAXONOMY_COLUMNS must be a JSON object like {"job_title_level": "By seniority"}')
    if not 0 <= share <= 1:
        raise ValueError("CONVERSATION_SHARE must be between 0 and 1.")

    contacts = load_contacts(contact_table, db_name, taxonomy, contacts_csv, require_job_title)
    print(f"Loaded {len(contacts):,} contacts.")

    if skip_generation:
        conversations = load_conversations(conversation_table, db_name, conversations_csv)
        print(f"Reusing {len(conversations):,} existing conversations.")
    else:
        conversations = generate_conversations(contacts, share, seed, today)
        save_conversations(conversations, conversation_table, db_name, conversations_csv)

    config = {
        "title": app_title,
        "org": org_name,
        "taxonomies": [{"col": c, "label": l} for c, l in taxonomy.items()],
        "columns": [c for c in contacts.columns],
        "conversation_types": CONVERSATION_TYPES,
        "current_user": f"{org_name} staff",
        "today": today.isoformat(),
        "today_label": today.strftime("%m/%d/%Y"),
        "file_slug": re.sub(r"[^a-z0-9]+", "-", org_name.lower()).strip("-") or "contacts",
    }
    html = render_html(build_payload(contacts, conversations, config))
    publish_report(
        html,
        report_name=app_title,
        report_desc=f"Relationship explorer demo for {org_name}.",
        local_filename=str(REPORT_DIR / OUTPUT_FILENAME),
    )


if __name__ == "__main__":
    main()