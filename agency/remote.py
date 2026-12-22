"""Optional remote worker transport over OpenSSH with fixed receiver command.

No network is used by default: callers must pass explicit approval before any
OpenSSH process is started. Nothing in data can alter the remote command, which
is fixed to ``python3 -m agency.remote --receive``.
"""
import argparse
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from threading import Thread
from typing import IO, Callable, Optional, Sequence

from .providers import MAX_OUTPUT_BYTES, MAX_PROMPT_BYTES, MAX_TIMEOUT, run_model

PROTOCOL_VERSION = 1
REMOTE_COMMAND = "python3 -m agency.remote --receive"
ALLOWED_PROVIDERS = ("neon", "claude")
# Wire limits: ASCII-escaped JSON needs at most 6 bytes per UTF-8 content byte
# (e.g. a control character becomes \u00XX), plus a bounded envelope.
MAX_PAYLOAD_BYTES = 6 * MAX_PROMPT_BYTES + 16_384
MAX_RESPONSE_BYTES = 6 * MAX_OUTPUT_BYTES + 16_384
MAX_HOST_LENGTH = 64

_HOST_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*$")
_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE", re.I)
_ENV_ALLOWED = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
    "TMPDIR",
)

Runner = Callable[..., str]


class RemoteError(RuntimeError):
    """A remote worker call failed; messages omit remote stderr and secrets."""


def validate_host(host: str) -> str:
    """Validate that host is a simple SSH config alias (no options, logins, or IPs)."""
    if type(host) is not str or not host or len(host) > MAX_HOST_LENGTH:
        raise RemoteError("invalid SSH host alias")
    if not _HOST_RE.fullmatch(host):
        raise RemoteError("invalid SSH host alias")
    return host


def validate_provider(provider: str) -> str:
    """Validate that provider is one of the allowed remote providers."""
    if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
        raise RemoteError("unsupported remote provider")
    return provider


def validate_request(request: str) -> str:
    """Validate non-empty bounded text request without null bytes."""
    if type(request) is not str or not request.strip() or "\0" in request:
        raise RemoteError("request must be non-empty text")
    if len(request.encode("utf-8", "replace")) > MAX_PROMPT_BYTES:
        raise RemoteError(f"request exceeds {MAX_PROMPT_BYTES} bytes")
    return request


def validate_timeout(timeout: int) -> int:
    """Validate whole-number timeout within bounds."""
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise RemoteError(f"timeout must be a whole number from 1 to {MAX_TIMEOUT}")
    return timeout


def _canonical_digest(payload: dict[str, object]) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_request_digest(
    *,
    version: int,
    request_id: str,
    approved: bool,
    provider: str,
    request: str,
    timeout: int,
) -> str:
    """Compute SHA-256 digest binding all request payload fields."""
    return _canonical_digest({
        "approved": approved,
        "id": request_id,
        "provider": provider,
        "request": request,
        "timeout": timeout,
        "version": version,
    })


def compute_response_digest(
    *,
    version: int,
    request_id: str,
    ok: bool,
    reply: str,
) -> str:
    """Compute SHA-256 digest binding all response payload fields."""
    return _canonical_digest({
        "id": request_id,
        "ok": ok,
        "reply": reply,
        "version": version,
    })


def build_ssh_command(ssh_executable: str, host: str, *, timeout: int) -> list[str]:
    """Build hardened OpenSSH argv targeting a fixed remote receiver command."""
    clean_host = validate_host(host)
    clean_timeout = validate_timeout(timeout)
    connect_timeout = min(clean_timeout, 15)
    return [
        ssh_executable,
        "-T",
        "-e", "none",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "PermitLocalCommand=no",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "ControlPersist=no",
        "-o", "Tunnel=no",
        "-o", f"ConnectTimeout={connect_timeout}",
        "--",
        clean_host,
        REMOTE_COMMAND,
    ]


def _child_env() -> dict[str, str]:
    """Allow-listed local environment variables only; never forward secrets."""
    env = {
        name: os.environ[name]
        for name in _ENV_ALLOWED
        if name in os.environ and not _SECRET_NAME.search(name)
    }
    env["NO_COLOR"] = "1"
    return env


def _drain(stream: IO[bytes], sink: bytearray, limit: int) -> None:
    try:
        with stream:
            while chunk := stream.read1(65536):  # type: ignore[attr-defined]
                sink += chunk[:max(limit + 1 - len(sink), 0)]
    except (OSError, ValueError):
        pass


def _feed(stream: IO[bytes], data: bytes) -> None:
    try:
        with stream:
            stream.write(data)
    except (OSError, ValueError):
        pass


def _has_waitid() -> bool:
    return all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT"))


def _exited_within(pid: int, timeout: int) -> bool:
    """Wait without reaping, so the process group id stays ours until we signal it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
            return True
        time.sleep(0.02)
    return False


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _wait_process(proc: subprocess.Popen, timeout: int) -> tuple[bool, int]:
    """Wait for proc up to timeout, signaling its process group only before reaping."""
    if _has_waitid():
        try:
            finished = _exited_within(proc.pid, timeout)
        except NotImplementedError:
            pass
        except OSError as exc:
            unsupported = (errno.ENOSYS, errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.ENOSYS))
            if exc.errno not in unsupported:
                _kill_group(proc.pid)
                proc.wait()
                raise
        except BaseException:
            _kill_group(proc.pid)
            proc.wait()
            raise
        else:
            _kill_group(proc.pid)
            return finished, proc.wait()
    try:
        return True, proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        return False, proc.wait()
    except BaseException:
        _kill_group(proc.pid)
        proc.wait()
        raise


def _run_ssh(argv: list[str], payload: bytes, timeout: int) -> bytes:
    out, err = bytearray(), bytearray()
    with tempfile.TemporaryDirectory(prefix="agency-remote-") as work:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=work,
                env=_child_env(),
                start_new_session=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError:
            raise RemoteError("ssh could not start") from None
        threads = [
            Thread(target=_drain, args=(proc.stdout, out, MAX_RESPONSE_BYTES), daemon=True),
            Thread(target=_drain, args=(proc.stderr, err, 65536), daemon=True),
            Thread(target=_feed, args=(proc.stdin, payload), daemon=True),
        ]
        for thread in threads:
            thread.start()
        try:
            finished, code = _wait_process(proc, timeout)
        finally:
            for thread in threads:
                thread.join(5)
    if not finished:
        raise RemoteError(f"remote worker timed out after {timeout} seconds")
    if len(out) > MAX_RESPONSE_BYTES:
        raise RemoteError("remote worker returned too much output")
    if code != 0:
        raise RemoteError(f"remote transport exited with status {code}")
    return bytes(out)


def _encode_request(provider: str, request: str, timeout: int) -> tuple[str, bytes]:
    request_id = secrets.token_hex(16)
    digest = compute_request_digest(
        version=PROTOCOL_VERSION,
        request_id=request_id,
        approved=True,
        provider=provider,
        request=request,
        timeout=timeout,
    )
    envelope = {
        "version": PROTOCOL_VERSION,
        "id": request_id,
        "approved": True,
        "provider": provider,
        "request": request,
        "timeout": timeout,
        "digest": digest,
    }
    encoded = json.dumps(envelope, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise RemoteError("encoded request exceeds payload limit")
    return request_id, encoded


def _decode_response(raw: bytes, expected_id: str) -> str:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RemoteError("remote worker returned malformed JSON") from None
    expected_keys = {"version", "id", "ok", "reply", "digest"}
    if not isinstance(body, dict) or set(body.keys()) != expected_keys:
        raise RemoteError("remote worker returned invalid response schema")
    if type(body["version"]) is not int or body["version"] != PROTOCOL_VERSION:
        raise RemoteError("remote worker returned unsupported protocol version")
    resp_id = body["id"]
    if type(resp_id) is not str or not hmac.compare_digest(resp_id, expected_id):
        raise RemoteError("remote worker returned mismatched request id")
    if type(body["ok"]) is not bool or not body["ok"]:
        raise RemoteError("remote worker reported failure")
    reply = body["reply"]
    if type(reply) is not str or not reply.strip():
        raise RemoteError("remote worker returned empty reply")
    if len(reply.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
        raise RemoteError("remote worker reply exceeds output limit")
    digest = body["digest"]
    if type(digest) is not str or not _DIGEST_RE.fullmatch(digest):
        raise RemoteError("remote worker returned invalid digest")
    expected_digest = compute_response_digest(
        version=PROTOCOL_VERSION,
        request_id=expected_id,
        ok=True,
        reply=reply,
    )
    if not hmac.compare_digest(digest, expected_digest):
        raise RemoteError("remote worker response digest mismatch")
    return reply.strip()


def run_remote(
    *,
    host: str,
    provider: str,
    request: str,
    timeout: int = 180,
    approve: bool = False,
    ssh_executable: Optional[str] = None,
) -> str:
    """Send one approved request to a trusted SSH host and return the verified reply."""
    if type(approve) is not bool or not approve:
        raise RemoteError("remote transport requires explicit approval")
    clean_host = validate_host(host)
    clean_provider = validate_provider(provider)
    clean_request = validate_request(request)
    clean_timeout = validate_timeout(timeout)

    exe = ssh_executable
    if exe is None:
        exe = shutil.which("ssh", path=os.environ.get("PATH", ""))
    if not exe:
        raise RemoteError("ssh executable not found on PATH")

    request_id, payload = _encode_request(clean_provider, clean_request, clean_timeout)
    argv = build_ssh_command(exe, clean_host, timeout=clean_timeout)
    raw_response = _run_ssh(argv, payload, clean_timeout)
    return _decode_response(raw_response, request_id)


def _read_bounded(stream: IO[bytes], limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise RemoteError("input payload exceeds limit")
    return data


def _parse_incoming_request(raw: bytes) -> tuple[str, str, str, int]:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RemoteError("malformed JSON payload") from None
    expected_keys = {"version", "id", "approved", "provider", "request", "timeout", "digest"}
    if not isinstance(body, dict) or set(body.keys()) != expected_keys:
        raise RemoteError("invalid request schema")
    if type(body["version"]) is not int or body["version"] != PROTOCOL_VERSION:
        raise RemoteError("unsupported protocol version")
    request_id = body["id"]
    if type(request_id) is not str or not _ID_RE.fullmatch(request_id):
        raise RemoteError("invalid request id")
    if type(body["approved"]) is not bool or not body["approved"]:
        raise RemoteError("request is not approved")
    provider = validate_provider(body["provider"])
    request = validate_request(body["request"])
    timeout = validate_timeout(body["timeout"])
    digest = body["digest"]
    if type(digest) is not str or not _DIGEST_RE.fullmatch(digest):
        raise RemoteError("invalid request digest")
    expected = compute_request_digest(
        version=PROTOCOL_VERSION,
        request_id=request_id,
        approved=True,
        provider=provider,
        request=request,
        timeout=timeout,
    )
    if not hmac.compare_digest(digest, expected):
        raise RemoteError("request digest mismatch")
    return request_id, provider, request, timeout


def _write_json(stream: IO[bytes], body: dict[str, object]) -> None:
    stream.write(json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    stream.flush()


def receive_request(
    stdin: IO[bytes],
    stdout: IO[bytes],
    *,
    runner: Runner = run_model,
) -> int:
    """Receive one bounded JSON request on stdin, run provider, and write JSON response."""
    request_id = ""
    try:
        raw = _read_bounded(stdin, MAX_PAYLOAD_BYTES)
        request_id, provider, request, timeout = _parse_incoming_request(raw)
    except RemoteError as exc:
        _write_json(stdout, {
            "version": PROTOCOL_VERSION,
            "id": request_id,
            "ok": False,
            "error": str(exc),
        })
        return 1

    try:
        reply = runner(provider, request, timeout=timeout)
    except Exception:
        _write_json(stdout, {
            "version": PROTOCOL_VERSION,
            "id": request_id,
            "ok": False,
            "error": "remote provider execution failed",
        })
        return 1

    if type(reply) is not str or not reply.strip():
        _write_json(stdout, {
            "version": PROTOCOL_VERSION,
            "id": request_id,
            "ok": False,
            "error": "remote provider returned no text",
        })
        return 1
    trimmed = reply.strip()
    if len(trimmed.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
        _write_json(stdout, {
            "version": PROTOCOL_VERSION,
            "id": request_id,
            "ok": False,
            "error": "remote provider output exceeds limit",
        })
        return 1

    digest = compute_response_digest(
        version=PROTOCOL_VERSION,
        request_id=request_id,
        ok=True,
        reply=trimmed,
    )
    _write_json(stdout, {
        "version": PROTOCOL_VERSION,
        "id": request_id,
        "ok": True,
        "reply": trimmed,
        "digest": digest,
    })
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agency.remote",
        description="Optional OpenSSH worker transport for Agency.",
    )
    parser.add_argument("--receive", action="store_true", help="Run as SSH remote receiver.")
    parser.add_argument("--host", help="Simple SSH config alias for the trusted remote host.")
    parser.add_argument("--provider", choices=ALLOWED_PROVIDERS, help="Remote provider name.")
    parser.add_argument("--request", help="Non-secret approved prompt text.")
    parser.add_argument("--timeout", type=int, default=180, help="Deadline in seconds (1..600).")
    parser.add_argument(
        "--approve",
        action="store_true",
        help="Explicitly approve invoking OpenSSH network transport.",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[IO[str]] = None,
    stderr: Optional[IO[str]] = None,
    ssh_executable: Optional[str] = None,
    runner: Runner = run_model,
) -> int:
    """CLI entry point for both sender and --receive modes."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.receive:
        return receive_request(sys.stdin.buffer, sys.stdout.buffer, runner=runner)

    if not args.approve:
        err.write("error: remote transport requires explicit approval with --approve\n")
        return 1
    if not args.host or not args.provider or not args.request:
        err.write("error: --host, --provider, and --request are required\n")
        return 2

    try:
        reply = run_remote(
            host=args.host,
            provider=args.provider,
            request=args.request,
            timeout=args.timeout,
            approve=True,
            ssh_executable=ssh_executable,
        )
    except RemoteError as exc:
        err.write(f"error: {exc}\n")
        return 1

    out.write(reply + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
