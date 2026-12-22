"""A single sandboxed Chromium target. DevTools never listens on a port."""

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def guard(url, method, base):
    if (method, url) not in {("GET", base), ("POST", base + "/submit")}:
        raise RuntimeError("The browser attempted a request outside the fixture.")


class Page:
    def __init__(self, read, write):
        self.read = read
        self.write = write
        self.buffer = bytearray()
        self.seq = 0
        self.session = None
        self.base = ""
        self.posts = []
        self.requests = 0

    def _send(self, method, **params):
        self.seq += 1
        data = {"id": self.seq, "method": method, "params": params}
        if self.session:
            data["sessionId"] = self.session
        view = memoryview(json.dumps(data).encode() + b"\0")
        while view:
            view = view[os.write(self.write, view):]
        return self.seq

    def _read(self, deadline):
        while b"\0" not in self.buffer:
            if not select.select([self.read], [], [], max(0, deadline - time.monotonic()))[0]:
                raise RuntimeError("Browser timed out waiting for the local fixture.")
            chunk = os.read(self.read, 65536)
            if not chunk:
                raise RuntimeError("Browser stopped. Check Chromium and its OS sandbox.")
            self.buffer.extend(chunk)
            if len(self.buffer) > 4_000_000:
                raise RuntimeError("Oversized browser response.")
        raw, _, self.buffer = self.buffer.partition(b"\0")
        return json.loads(raw)

    def call(self, method, **params):
        if method == "Page.navigate":
            # Chromium may speculatively open TCP before request interception.
            guard(params["url"], "GET", self.base)
        number = self._send(method, **params)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            data = self._read(deadline)
            if data.get("id") == number:
                if "error" in data:
                    raise RuntimeError(f"Browser command failed: {method}.")
                return data["result"]
            event = data.get("method")
            if event in ("Fetch.requestPaused", "Network.requestWillBeSent"):
                args = data["params"]
                request = args["request"]
                guard(request["url"], request["method"], self.base)
                if event == "Fetch.requestPaused":
                    self._send("Fetch.continueRequest", requestId=args["requestId"])
                else:
                    self.requests += 1
                    if request["method"] == "POST":
                        self.posts.append(json.loads(request["postData"]))
        raise RuntimeError("Browser operation timed out.")

    def evaluate(self, expression):
        reply = self.call("Runtime.evaluate", expression=expression, awaitPromise=True,
                          returnByValue=True)
        if "exceptionDetails" in reply:
            raise RuntimeError("The form did not complete its local check.")
        return reply["result"]["value"]

    def visit(self, base):
        self.base = base
        self.posts.clear()
        if self.call("Page.navigate", url=base).get("errorText"):
            raise RuntimeError("Could not load the local form.")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.evaluate("location.href === " + json.dumps(base) +
                             " && document.readyState === 'complete' && !!window.attempt"):
                return
            time.sleep(.02)
        raise RuntimeError("The local form was not ready.")

    def attach(self):
        target = self.call("Target.createTarget", url="about:blank")
        self.session = self.call("Target.attachToTarget", flatten=True, **target)["sessionId"]
        self.call("Page.enable")
        self.call("Network.enable")
        self.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
        self.call("Emulation.setDeviceMetricsOverride", width=500, height=350,
                  deviceScaleFactor=1.5, mobile=False)


@contextmanager
def chromium(browser):
    if os.name != "posix":
        raise RuntimeError("The browser showcase requires a POSIX system with Chrome.")
    options = [browser] if browser else ["google-chrome", "chromium", "chromium-browser"]
    executable = next((shutil.which(b) for b in options if shutil.which(b)), None)
    if not executable:
        raise RuntimeError("Chrome or Chromium required. Use --browser with its executable path.")
    with tempfile.TemporaryDirectory(prefix="agency-browser-") as home:
        incoming, write = os.pipe()
        read, outgoing = os.pipe()
        proc = None
        try:
            cmd = [sys.executable, "-IB", str(Path(__file__).with_name("_launch.py")),
                   str(incoming), str(outgoing), os.path.abspath(executable),
                   "--headless=new", "--remote-debugging-pipe", "--user-data-dir=" + home + "/profile",
                   "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                   "--disable-background-networking", "--disable-sync", "--disable-quic",
                   "--disable-component-update", "--disable-domain-reliability",
                   "--disable-gpu", "--disable-dev-shm-usage", "--disable-breakpad",
                   "--disable-features=MediaRouter,OptimizationHints,Translate",
                   "--proxy-server=http://127.0.0.1:0", "--proxy-bypass-list=127.0.0.1",
                   "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "about:blank"]
            try:
                proc = subprocess.Popen(cmd, cwd=home, env={"HOME": home, "PATH": os.defpath,
                                        "TMPDIR": home, "LANG": "C.UTF-8"},
                                        pass_fds=(incoming, outgoing), start_new_session=True,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
            finally:
                os.close(incoming)
                os.close(outgoing)
            page = Page(read, write)
            page.attach()
            yield page
            page.session = None
            page.call("Browser.close")
            if proc.wait(timeout=8) != 0:
                raise RuntimeError("The browser exited unsuccessfully.")
        finally:
            os.close(read)
            os.close(write)
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
