"""Serve an in-memory form. The only persistent results are fictional measurements."""

import http.client
import json
import re
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORM = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>Contact support</title><link rel="icon" href="data:,">
<style>
*{box-sizing:border-box}body{margin:0;background:#fff;color:#182338;
font-family:Arial,sans-serif;padding:24px 32px;font-size:15px}
header,.line,footer{display:flex;align-items:center;justify-content:space-between}
header{border-bottom:1px solid #e1e6ed;padding-bottom:16px}
h1{margin:0;font-size:21px;letter-spacing:-.6px}
small{color:#51647b;font-size:13px}
#top{height:48px;display:flex;align-items:center}
.line{height:24px}label{font-weight:bold}
#hint{color:#ab3226;font-size:14px;font-weight:bold}
textarea{font:inherit;padding:12px;resize:none;display:block;margin:6px 0 18px;
width:100%;height:105px;border:1px solid #9baabb;border-radius:7px;background:#fbfcfe}
textarea[aria-invalid=true]{border:2px solid #cb4e39;background:#fffaf8}
button{color:white;background:#116e61;border:none;border-radius:7px;
padding:11px 22px;font:600 15px Arial,sans-serif}
output{font-size:14px;color:#106256;font-weight:bold}
</style>
<header><h1>Contact support</h1><small id="who"></small></header>
<div id="top"></div><form>
<div class="line"><label for="message">Message</label></div>
<textarea id="message" placeholder="How can we help?"></textarea>
<footer><output role="status"></output><button type="submit">Send request</button></footer>
</form>
<script>
const form = document.querySelector('form'), field = document.querySelector('textarea');
const statusLine = document.querySelector('output'), version = REVISION;
let signedIn, marker, sent;
form.addEventListener('submit', event => {
  event.preventDefault();
  sent = submit();
});
async function submit() {
  if (!signedIn) {
    statusLine.textContent = 'Please sign in to send a request.';
  } else if (!field.value.trim()) {
    const hint = document.createElement('span');
    hint.id = 'hint';
    hint.textContent = 'Please enter a message.';
    document.querySelector(version === 1 ? '#top' : '.line').append(hint);
    field.setAttribute('aria-invalid','true');
    field.setAttribute('aria-describedby','hint');
  } else {
    const reply = await fetch(location.pathname + '/submit', {
      method: 'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({marker, message:field.value})
    });
    if (!reply.ok || (await reply.json()).marker !== marker) throw Error();
    statusLine.textContent = 'Request received.';
  }
  return true;
}
const box = element => {
  const {top, bottom, left, right} = element.getBoundingClientRect();
  return {top, bottom, left, right};
};
window.attempt = async (key, auth, text) => {
  marker = key;
  signedIn = auth;
  document.getElementById('who').textContent = auth ? 'Signed in' : 'Signed out';
  field.value = text;
  document.querySelector('button').click();
  const complete = await sent;
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const hint = document.getElementById('hint');
  return {
    complete, revision:version, text:(hint || statusLine).innerText,
    hints:document.querySelectorAll('[id=hint]').length,
    exact_hints:document.body.innerText.split('Please enter a message.').length - 1,
    hint_box:hint ? box(hint) : null, field_box:box(field),
    form_box:box(form), label_box:box(document.querySelector('label')),
    associated:field.getAttribute('aria-describedby') === 'hint'
  };
};
</script></html>"""


def healthy(response, run, revision):
    if response != {"run": run, "revision": revision, "ok": True}:
        raise RuntimeError("Stale or unhealthy local receiver.")


@contextmanager
def receiver(revision):
    key = secrets.token_hex(16)
    prefix = "/" + key
    document = FORM.replace("REVISION", str(revision)).encode()
    records = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def reply(self, body, mime="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
                             "form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != host:
                self.send_error(403)
            elif self.path == prefix:
                self.reply(document, "text/html; charset=utf-8")
            elif self.path == prefix + "/health":
                self.reply(json.dumps({"run": key, "revision": revision, "ok": True}).encode())
            else:
                self.send_error(404)

        def do_POST(self):
            if (self.path != prefix + "/submit" or self.headers.get("Host") != host
                    or self.headers.get("Origin") != "http://" + host
                    or self.headers.get("Content-Type") != "application/json"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 512:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
                if (set(body) != {"marker", "message"} or not body["message"].strip()
                        or not re.fullmatch("[a-f0-9]{16}", body["marker"])):
                    raise ValueError
            except (TypeError, ValueError, AttributeError):
                self.send_error(400)
                return
            with lock:
                records.append(body)
            self.reply(json.dumps({"marker": body["marker"]}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        host = f"127.0.0.1:{server.server_port}"

        def snapshot():
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("GET", prefix + "/health")
                response = conn.getresponse()
                if response.status != 200:
                    raise RuntimeError("Local receiver failed its health check.")
                healthy(json.loads(response.read(512)), key, revision)
            finally:
                conn.close()
            with lock:
                return records.copy()

        worker = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        worker.start()
        try:
            yield "http://" + host + prefix, snapshot
        finally:
            server.shutdown()
            worker.join()
