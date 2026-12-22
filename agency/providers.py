"""Live model providers behind fixed command lines or trusted Python callbacks.

Each built-in provider is one fixed executable name with fixed flags; nothing in
a plan or prompt can choose the program, the flags or a fallback provider.
``neon`` has no default model: the operator names one in ``AGENCY_NEON_MODEL``,
and a missing or invalid value is refused before any process starts.

Honest limits: this is process hygiene (empty working directory, reduced
environment, own process group, bounded input and output), not OS isolation.
The child runs as the current user, and tool denial depends on each CLI
honouring its own flags. POSIX only. Prompts for ``neon`` travel in the argument
list, so send only non-secret prompts. ``codex`` is deliberately absent: its
read-only sandbox still lets the model run commands, so tools cannot be turned
off. ``grok`` exists only when the host registers a callback for it.
"""
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from threading import Lock, Thread
from typing import IO, Callable, Optional

MAX_PROMPT_BYTES = 100_000
MAX_OUTPUT_BYTES = 1_000_000
MAX_TIMEOUT = 600
NEON_MODEL_ENV = "AGENCY_NEON_MODEL"
NEON_MODEL_ERROR = (f"neon needs {NEON_MODEL_ENV} set to a Neon model ID, "
                    "such as gemini-4-neon-high")
# Tool-denial settings handed to ``agy --settings`` (enforced by the CLI, not OS isolation).
NEON_SETTINGS = {
    "permissions": {
        "deny": [
            "read_file(*)", "write_file(*)", "command(*)",
            "read_url(*)", "execute_url(*)", "mcp(*)",
        ]
    }
}

ModelCallback = Callable[[str, int], str]
Command = tuple[list[str], Optional[str]]

# Allow-listed local process environment variables (includes desktop login sockets).
_ENV_ALLOWED = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
                "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE", re.I)
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# Neon family only; the fixed prefix also means a value can never be read as an option.
_NEON_MODEL = re.compile(r"gemini-[0-9]{1,2}(?:\.[0-9]{1,2})?-neon(?:-[a-z0-9]{1,16})?")


class ProviderError(RuntimeError):
    """A provider call failed; the message omits provider stderr and exception names."""


@dataclass(frozen=True)
class _Cli:
    executable: str
    command: Callable[[str, str, int, str], Command]
    reply: Callable[[str], str]


def _neon_model() -> str:
    """Return the operator's model ID; the error never repeats a rejected value."""
    model = os.environ.get(NEON_MODEL_ENV, "")
    if not _NEON_MODEL.fullmatch(model):
        raise ProviderError(NEON_MODEL_ERROR)
    return model


def _neon_command(exe: str, prompt: str, timeout: int, scratch: str) -> Command:
    return [exe, "--no-server", "--disable-slash-commands", "--model", _neon_model(),
            "--settings", json.dumps(NEON_SETTINGS), "--output-format", "json",
            "--print-timeout", f"{timeout}s", "--print",
            "Use no tools. Answer only this brief:\n" + prompt], None


def _neon_reply(output: str) -> str:
    try:
        body = json.loads(output)
    except ValueError:
        raise ProviderError("neon returned output that is not JSON") from None
    if not isinstance(body, dict) or body.get("status") != "SUCCESS":
        raise ProviderError("neon did not report SUCCESS")
    num_turns = body.get("num_turns")
    if type(num_turns) is not int or num_turns != 1:
        raise ProviderError("neon did not complete in a single turn")
    return body.get("response")  # type: ignore[return-value]  # checked by _checked


def _claude_command(exe: str, prompt: str, timeout: int, scratch: str) -> Command:
    return [exe, "-p", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--setting-sources", "", "--output-format", "text"], prompt


def _text_reply(output: str) -> str:
    return output


_CLIS: dict[str, _Cli] = {
    "neon": _Cli("agy", _neon_command, _neon_reply),
    "claude": _Cli("claude", _claude_command, _text_reply),
}
_callbacks: dict[str, ModelCallback] = {}
_lock = Lock()


def supported_providers() -> tuple[str, ...]:
    """Built-in command-line providers followed by registered callbacks."""
    with _lock:
        return (*_CLIS, *_callbacks)


def register_model(name: str, callback: ModelCallback) -> None:
    """Trusted host API: add ``callback(prompt, timeout) -> str`` under a new name.

    Existing names are never replaced. A callback runs in this process and must
    honour the timeout itself.
    """
    if type(name) is not str or not _NAME.fullmatch(name) or not callable(callback):
        raise ProviderError("invalid provider registration")
    with _lock:
        if name in _CLIS or name in _callbacks:
            raise ProviderError(f"provider {name} is already defined")
        _callbacks[name] = callback


def unregister_model(name: str) -> None:
    """Remove a registered callback; built-in providers are unaffected."""
    with _lock:
        _callbacks.pop(name, None)


def run_model(provider: str, prompt: str, *, timeout: int = 90) -> str:
    """Send one approved, non-secret prompt to exactly the named provider."""
    _check_request(prompt, timeout)
    with _lock:
        callback = _callbacks.get(provider) if type(provider) is str else None
    if callback is not None:
        return _checked(provider, _run_callback(provider, callback, prompt, timeout))
    cli = _CLIS.get(provider) if type(provider) is str else None
    if cli is None:
        raise ProviderError("unsupported provider; choose one of: "
                            + ", ".join(supported_providers()))
    exe = shutil.which(cli.executable, path=os.environ.get("PATH", ""))
    if exe is None:
        raise ProviderError(f"{provider} is not installed: {cli.executable} not found on PATH")
    with tempfile.TemporaryDirectory(prefix="agency-") as scratch:
        work = os.path.join(scratch, "work")
        os.mkdir(work, 0o700)
        argv, stdin = cli.command(os.path.abspath(exe), prompt, timeout, scratch)
        output = _run_cli(provider, argv, stdin, work, timeout)
    return _checked(provider, cli.reply(output))


def _check_request(prompt: str, timeout: int) -> None:
    if type(prompt) is not str or not prompt.strip() or "\0" in prompt:
        raise ProviderError("prompt must be non-empty text")
    if len(prompt.encode("utf-8", "replace")) > MAX_PROMPT_BYTES:
        raise ProviderError(f"prompt exceeds {MAX_PROMPT_BYTES} bytes")
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise ProviderError(f"timeout must be a whole number from 1 to {MAX_TIMEOUT}")


def _checked(provider: str, reply: object) -> str:
    if type(reply) is not str or not reply.strip():
        raise ProviderError(f"{provider} returned no text")
    if len(reply.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
        raise ProviderError(f"{provider} returned too much output")
    return reply.strip()


def _run_callback(provider: str, callback: ModelCallback, prompt: str, timeout: int) -> object:
    try:
        return callback(prompt, timeout)
    except Exception:
        raise ProviderError(f"{provider} callback failed") from None


def _child_env() -> dict[str, str]:
    """Allow-listed variables only, so API keys cannot change who is billed."""
    env = {name: os.environ[name] for name in _ENV_ALLOWED
           if name in os.environ and not _SECRET_NAME.search(name)}
    env["NO_COLOR"] = "1"
    return env


def _drain(stream: IO[bytes], sink: bytearray) -> None:
    """Keep at most the limit plus one byte; discard the rest so the child never blocks."""
    try:
        with stream:
            while chunk := stream.read1(65536):  # type: ignore[attr-defined]
                sink += chunk[:max(MAX_OUTPUT_BYTES + 1 - len(sink), 0)]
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
            _kill_group(proc.pid)  # also stops any helpers the child left behind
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


def _run_cli(provider: str, argv: list[str], stdin: Optional[str], work: str,
             timeout: int) -> str:
    """Run one fixed command in its own process group and return bounded stdout."""
    out, err = bytearray(), bytearray()
    try:
        proc = subprocess.Popen(
            argv, cwd=work, env=_child_env(), start_new_session=True,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        raise ProviderError(f"{provider} could not start") from None
    threads = [Thread(target=_drain, args=(proc.stdout, out), daemon=True),
               Thread(target=_drain, args=(proc.stderr, err), daemon=True)]
    if stdin is not None:
        threads.append(Thread(target=_feed, args=(proc.stdin, stdin.encode("utf-8", "replace")),
                              daemon=True))
    for thread in threads:
        thread.start()
    try:
        finished, code = _wait_process(proc, timeout)
    finally:
        for thread in threads:
            thread.join(5)
    if not finished:
        raise ProviderError(f"{provider} timed out after {timeout} seconds")
    if len(out) > MAX_OUTPUT_BYTES:
        raise ProviderError(f"{provider} returned too much output")
    if code != 0:
        raise ProviderError(f"{provider} exited with status {code}")
    return bytes(out).decode("utf-8", "replace")
