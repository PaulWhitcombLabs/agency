"""A portable reader. Screens and trace data are embedded, with no active receiver."""

import base64
import json


def render(trace, result, screens):
    initial = trace.get("initial", {})
    runs = []
    if initial.get("events"):
        runs.append({"tasks": initial["tasks"], "events": initial["events"],
                     "outputs": initial["outputs"], "status": initial["summary"]["status"]})
    runs.append({"tasks": trace.get("tasks", []), "events": trace.get("events", [])[len(initial.get("events", [])):],
                 "outputs": trace.get("outputs", {}), "status": trace.get("summary", {}).get("status", "")})
    payload = {"cases": result["cases"], "network": result["network"], "runs": runs,
               "screens": {k: base64.b64encode(v).decode("ascii") for k, v in screens.items()}}
    # Even if a task contains markup, it is JSON data, never executable markup.
    data = json.dumps(payload, ensure_ascii=True).replace("<", r"\u003c")
    return HTML.replace("REPORT_DATA", data)


HTML = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<title>Agency · Support form replay</title>
<style>
*{box-sizing:border-box}
:root{--ink:#17273b;--muted:#516379;--rule:#d6dfe7;--teal:#086655;--mint:#ddf4ec;
--rust:#993e18;--peach:#ffeadc;color:var(--ink);font-family:system-ui,sans-serif;background:#f2f5f8}
body,h1,h2,h3,p,figure{margin:0}
body{font-size:15px;line-height:1.5}
button{font:inherit;cursor:pointer;border:0;color:inherit;background:none}
button:focus-visible,summary:focus-visible,a:focus-visible{outline:3px solid #2874d4;outline-offset:4px}
button:hover{color:var(--teal);background:#edf8f4}
button,summary{touch-action:manipulation}
.wrap{width:min(1112px,92%);margin:auto}
header{background:#fff;border-bottom:1px solid var(--rule)}
header .wrap,.row,.brand,.tools,nav,figcaption,.stat,.entry,.panel-head{display:flex;align-items:center}
header .wrap,.row,figcaption,.panel-head{justify-content:space-between;gap:12px}
header .wrap{min-height:66px}
.brand{gap:10px;font-size:21px;font-weight:750;letter-spacing:-.9px}
.brand svg{width:32px;height:32px}
.brand small{font-weight:500;color:var(--muted);font-size:14px;letter-spacing:0;border-left:1px solid var(--rule);padding-left:12px;margin-left:4px}
nav{gap:12px}
nav button{font-size:14px;color:var(--muted);font-weight:600;padding:20px 12px 18px;border-bottom:3px solid transparent}
nav button[aria-pressed=true]{border-color:var(--teal);color:var(--teal)}
.status{font-size:13px;display:inline-flex;align-items:center;color:var(--teal);gap:8px;font-weight:650}
.status:before{content:"";width:7px;height:7px;background:#158770;border-radius:50%;box-shadow:0 0 0 4px #ddf4ec}
main{padding:32px 0 28px}
.kicker,.number,.stamp,code,.metric,.pill{font-family:ui-monospace,"Liberation Mono",monospace;font-variant-numeric:tabular-nums}
.kicker{color:var(--teal);font-size:12px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase}
h1{font-size:clamp(27px,3vw,38px);line-height:1.2;letter-spacing:-1.6px;font-weight:720;margin:7px 0 8px}
h2{font-size:20px;letter-spacing:-.5px}h3{font-size:17px;letter-spacing:-.3px}
p{color:var(--muted)}.intro{font-size:16px;max-width:830px}
.tools{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;padding:5px;background:#e3eaf0;border-radius:12px;margin:23px 0 21px}
.tools button{display:flex;align-items:center;justify-content:center;gap:11px;padding:11px 8px;border-radius:8px;font-weight:600;color:#486075;font-size:14px}
.tools button[aria-pressed=true]{color:white;background:#183149;box-shadow:0 2px 5px #1232}
.number{font-weight:500;font-size:12px;opacity:.88}
.tools button[aria-pressed=true] .number{color:#a1f0db}
.pair,.stats,.jobs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}
.card{background:white;border:1px solid var(--rule);border-radius:15px;overflow:hidden;box-shadow:0 2px 5px #1d2b4105}
figcaption,.panel-head{border-bottom:1px solid #e3e9ef;padding:14px 21px}
figcaption strong{font-size:16px;letter-spacing:-.25px}
.pill{font-size:12px;background:#edf2f7;border-radius:5px;padding:4px 7px;margin-right:10px;color:#41566e}
.badge{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:7px;font-size:13px;font-weight:650;background:var(--mint);color:var(--teal)}
.fail{background:var(--peach);color:var(--rust)}
img{display:block;width:100%;max-width:500px;margin:auto;height:auto}
.stat{padding:13px 21px;border-top:1px solid #e3e9ef;justify-content:space-between;gap:6px;
font-size:13px;background:#fbfcfe;color:var(--muted)}
.metric{font-weight:600;font-size:13px;color:var(--ink)}
aside{margin-top:20px;background:#132c43;color:white;border-radius:14px;padding:19px 23px;display:flex;align-items:center;gap:20px;justify-content:space-between}
aside p{color:#c7d3df;margin-top:4px;font-size:14px}
aside .kicker{color:#89e2c9}
aside button{border:1px solid #547187;font-size:14px;font-weight:600;border-radius:8px;padding:10px 14px}
.actions{display:flex;gap:10px;flex-wrap:wrap;flex-shrink:0}.actions .primary{background:#b0f1da;color:#173d38;border-color:#b0f1da}
.actions .primary:hover{background:white}
footer{margin-top:22px;font-size:13px;color:var(--muted)}
.stats{grid-template-columns:repeat(3,1fr);gap:12px;margin:20px 0}
.stats div{padding:16px 20px}.stats strong{display:block;font-size:27px}.stats span{color:var(--muted);font-size:14px}
.body{padding:20px}
.body p+p{margin-top:12px}
dl{margin:0;display:grid;grid-template-columns:auto minmax(0,1fr);gap:12px 20px}
dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
pre{margin:12px 0 0;background:#f3f6f9;color:var(--ink);padding:15px;border-radius:9px;white-space:pre-wrap;overflow-wrap:anywhere}
details{margin-top:16px;color:var(--muted);font-size:14px}summary{cursor:pointer;color:var(--teal);font-weight:600}
details code{display:block;margin-top:6px;overflow-wrap:anywhere}.jobs{grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-top:24px}
.jobs button{text-align:left;padding:15px 18px;line-height:1.7}
.jobs button[aria-pressed=true]{box-shadow:inset 0 0 0 2px var(--teal);border-color:var(--teal);background:#f5fffc}
.jobs strong,.jobs span{display:block;overflow-wrap:anywhere}.jobs .stamp{color:var(--muted);font-size:13px}
.runs{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:12px}
.runs button{padding:9px 13px;border:1px solid var(--rule);border-radius:8px;font-weight:600;background:white}
.runs button[aria-pressed=true]{color:white;background:var(--teal)}
.trace{margin-top:20px}.entry{display:grid;grid-template-columns:60px 80px minmax(90px,1fr) 2fr;gap:16px;border-top:1px solid #e3e9ef;padding:14px 0;overflow-wrap:anywhere}
.entry:first-child{margin-top:20px}
.entry .stamp{color:var(--muted);font-size:13px}
.paused{color:var(--rust)}.complete{color:var(--teal)}
@media(max-width:890px){
.brand small{display:none}aside{align-items:flex-start;flex-direction:column}
.pair{gap:12px}figcaption,.stat{padding:12px;flex-wrap:wrap}.stat{font-size:12px}
.tools button{gap:6px}.jobs{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media(max-width:740px){
header .wrap{flex-wrap:wrap;gap:0;padding-top:12px}.brand small{display:block}
nav{order:3;width:100%;justify-content:space-between;margin-top:8px;gap:2px}nav button{padding:9px 8px}
main{padding-top:22px}.pair{grid-template-columns:1fr;gap:16px}.tools{grid-template-columns:repeat(2,1fr);margin:18px 0}
.tools button{justify-content:flex-start;padding-left:12px;font-size:13px}
.stats div{padding:12px}.stats{gap:6px}.stats span{font-size:12px}aside{padding:18px}
.actions button{padding:9px 10px;font-size:13px}.entry{grid-template-columns:50px 1fr 1fr;gap:6px}
.entry p{grid-column:2/-1}.intro{font-size:15px}dl{font-size:14px;gap:10px}
footer.row{align-items:flex-start;flex-direction:column}
}
@media(max-width:385px){.brand small{display:none}.number{display:none}.jobs button{padding:10px}}
</style></head>
<body>
<header><div class="wrap">
<div class="brand"><svg viewBox="0 0 36 36" aria-hidden="true"><rect width="36" height="36" rx="10" fill="#13334a"/>
<path d="M9 9Q17 9 18 18Q17 27 9 27M9 18H27" fill="none" stroke="#86e4c6" stroke-width="2.1"/>
<g fill="white"><circle cx="9" cy="9" r="2.5"/><circle cx="9" cy="18" r="2.5"/><circle cx="9" cy="27" r="2.5"/></g>
<circle cx="27" cy="18" r="3.5" fill="#86e4c6"/></svg>Agency<small>Local showcase</small></div>
<nav aria-label="Explore this run"><button>Compare forms</button><button>Workflow</button><button>Evidence</button></nav>
<span class="status">Offline replay</span></div></header>
<main class="wrap">
<div id="heading" aria-live="polite" aria-atomic="true"></div>
<div class="tools" role="group" aria-label="Choose a measured case"></div>
<div id="view"></div>
<footer class="row"><span>Fictional support form · Scripted workers · Local browser measurements</span><span>No live accounts</span></footer>
<noscript>Open this saved report with JavaScript enabled to switch cases.</noscript>
</main>
<script type="application/json" id="data">REPORT_DATA</script>
<script>
'use strict';
const data = JSON.parse(document.getElementById('data').textContent);
const $ = selector => document.querySelector(selector);
const esc = value => String(value).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const cases = [
  ['Blank message','Move the hint beside Message','A signed-in visitor sends a blank form. Keep the wording, move the hint to the field and send nothing.','build'],
  ['Signed out','Ask the visitor to sign in','A signed-out visitor enters a valid message. Both versions should ask for sign-in and send nothing.','access'],
  ['First request','Receive one request','A signed-in visitor enters a valid message. Check that one matching request reached each local receiver.','review'],
  ['Second request','Count the second request separately','A second valid message gets its own marker. Each receiver should now have two different requests.','review']
];
let mode = 0, choice = 0, job = 'build', run = 0;
const reasons = {
  build:'The builder needs a field name to position the hint. The checker waits for the layout.',
  access:'The developer can specify the sign-in rule while the builder waits. This keeps signed-out requests from being sent.',
  copy:'The writer can preserve the exact hint before its location is known.',
  review:'The checker needs the layout, sign-in rule and wording together. The browser measures the two example forms separately.'
};
const tabs = [...document.querySelectorAll('nav button')];
$('.tools').innerHTML = cases.map((c,i) => '<button><span class="number">0'+(i+1)+'</span>'+c[0]+'</button>').join('');
const buttons = [...document.querySelectorAll('.tools button')];
tabs.forEach((b,i)=> b.onclick=()=>{mode=i; draw()});
buttons.forEach((b,i)=> b.onclick=()=>{choice=i;job=cases[i][3];draw()});
function title(c) {
  const names = ['Browser comparison','Scripted workflow','Measured evidence'];
  const heads = [c[1],'Follow the work behind the form','Inspect each request'];
  const intros = [c[2],'The coordinator assigns work and waits for missing inputs. Select a task to see its actual recorded steps. Worker responses are scripted.','Compare the browser’s outgoing submissions with each local receiver’s records after processing. Form loads are counted separately.'];
  $('#heading').innerHTML = '<div class="kicker">'+names[mode]+' &nbsp; / &nbsp; Case 0'+(choice+1)+' of 04</div><h1>'+heads[mode]+'</h1><p class="intro">'+intros[mode]+'</p>';
}
function version(c) {
  return '<strong><span class="pill">V'+c.version+'</span>'+(c.version===1?'Baseline':'Revised')+'</strong>';
}
function capture(c) {
  const fault=c.placement_pass===false;
  const detail = choice===0 ? (fault?'Above the form':'Beside Message') :
                 choice===1 ? 'Sign-in required' : c.total+' received so far';
  const verdict = (fault?'Placement failed':choice===0?'Placement passed':'Expected result');
  return '<figure class="card"><figcaption>'+version(c)+'<span class="badge '+(fault?'fail':'')+'">'+
    (fault?'× ':'✓ ')+verdict+'</span></figcaption><img width="500" height="350" src="data:image/png;base64,'+
    data.screens[c.screen]+'" alt="Captured version '+c.version+' form. '+esc(c.text)+' '+detail+
    '"><div class="stat"><span>'+detail+'</span><span class="metric">'+c.count+' matching request'+(c.count===1?'':'s')+'</span></div></figure>';
}
function receipt(c) {
  const position = choice===0 ? '<dt>Hint top</dt><dd>'+c.hint_box.top+' px</dd><dt>Message box top</dt><dd>'+c.field_box.top+' px</dd>' : '';
  return '<section class="card"><div class="panel-head">'+version(c)+'<span class="badge">Processed</span></div>'+
    '<div class="body"><dl><dt>Marker</dt><dd><code>'+esc(c.marker)+'</code></dd><dt>Screen</dt><dd>'+esc(c.text)+'</dd>'+position+
    '<dt>Browser POSTs</dt><dd>'+c.posts+'</dd><dt>Receiver matches</dt><dd>'+c.count+'</dd><dt>Receiver total</dt><dd>'+c.total+
    '</dd><dt>Health</dt><dd>Same version verified</dd></dl><h3 style="margin-top:20px">Submission body</h3><pre>'+
    (c.posts?esc(JSON.stringify(c.payloads[0],null,2)):'No submission sent')+'</pre><details><summary>Screenshot record</summary><code>'+
    esc(c.screen)+'</code><code>SHA-256 '+esc(c.sha256)+'</code></details></div></section>';
}
function stats() {
  const n=data.network;
  return '<div class="stats">'+[[n.form_loads,'Form loads'],[n.submissions,'Submissions'],[n.loopback_requests,'Browser requests']].map(
    ([v,label])=>'<div class="card"><strong>'+v+'</strong><span>'+label+' · all cases</span></div>').join('')+'</div>';
}
function workflow() {
  const selected=data.runs[run];
  if (!selected.tasks.length) return '<p>No task trace was provided for this run.</p>';
  const t=selected.tasks.find(t=>t.id===job) || selected.tasks[0];
  const toggles=data.runs.map((r,i)=>'<button data-run="'+i+'" aria-pressed="'+(i===run)+'">Run '+(i+1)+' · '+esc(r.status)+'</button>').join('');
  const explanation=run===0?'Which field needs the hint? The builder waits. Sign-in and wording can proceed.':
    'The example supplies “Message”. The coordinator reruns the work, then the checker receives all three results.';
  const items=selected.tasks.map((task,i)=>'<button class="card" data-job="'+i+'" aria-pressed="'+(t===task)+'">'+
    '<span class="kicker">'+esc(task.role)+'</span><strong>'+esc(task.id)+'</strong><span class="stamp">'+esc(task.skill)+' · '+esc(task.status)+'</span></button>');
  const entries=selected.events.filter(e=>e.task===t.id).map(e=>'<div class="entry"><span class="stamp">#'+esc(e.seq)+'</span><span>Step '+esc(e.step)+
    '</span><strong class="'+esc(e.kind)+'">'+esc(e.kind)+'</strong><p>'+esc(e.detail)+'</p></div>');
  return '<div class="runs" role="group" aria-label="Choose a coordinator run">'+toggles+'</div><p>'+explanation+'</p><div class="jobs" role="group" aria-label="Inspect a task">'+items.join('')+'</div><section class="trace card"><div class="panel-head"><h2>'+
    esc(t.role)+' · '+esc(t.id)+'</h2><span class="pill">'+esc(t.status)+'</span></div><div class="body"><dl><dt>Context</dt><dd>'+
    esc(t.context.join(', ')||'None')+'</dd><dt>Waits for</dt><dd>'+esc(t.depends_on.join(', ')||'No other task')+
    '</dd><dt>Output</dt><dd>'+esc(selected.outputs[t.output] || 'Waiting for input')+'</dd></dl>'+entries.join('')+'</div></section>';
}
function draw() {
  tabs.forEach((b,i)=>b.setAttribute('aria-pressed',mode===i));
  buttons.forEach((b,i)=>b.setAttribute('aria-pressed',choice===i));
  title(cases[choice]);
  const selected = data.cases.filter(c=>c.attempt===choice);
  const content = mode===1 ? workflow() : (mode===2?stats():'')+
    '<div class="pair">'+selected.map(mode===0?capture:receipt).join('')+'</div>';
  const labels=['Compare forms','Trace the work','Inspect evidence'];
  const next=[[1,2],[0,2],[1,0]][mode];
  const help = [
    ['Captured in a real browser','These are saved screens. Choose another case above or inspect the receiver records.'],
    ['Why this task matters',reasons[job] || 'Select a task to inspect the recorded steps.'],
    ['Where the numbers come from','Each version starts with an empty receiver. The browser loaded each form once per case. Separate health checks are excluded.']
  ][mode];
  $('#view').innerHTML=content+'<aside><div><h3>'+help[0]+'</h3><p>'+help[1]+'</p></div><div class="actions">'+
    next.map((n,i)=>'<button data-nav="'+n+'" class="'+(i?'primary':'')+'">'+labels[n]+' →</button>').join('')+'</div></aside>';
  document.querySelectorAll('[data-nav]').forEach(b=>b.onclick=()=>{
    const tab=tabs[b.dataset.nav];tab.click();tab.focus();
  });
  document.querySelectorAll('[data-run]').forEach(b=>b.onclick=()=>{
    run=Number(b.dataset.run);draw();document.querySelectorAll('[data-run]')[run].focus();
  });
  document.querySelectorAll('[data-job]').forEach(b=>b.onclick=()=>{
    const id=b.dataset.job;job=data.runs[run].tasks[id].id;draw();document.querySelectorAll('[data-job]')[id].focus();
  });
}
draw();
</script></body></html>"""
