"""Trusted local stdio bridges registered through ``agency.providers``.

This module lets a host register an explicit, preinstalled local executable as a
named model provider via ``register_bridge(name, executable, *, approve=False)``.
It does not ship, wrap, or imply support for any vendor-specific CLI: the caller
supplies and approves its own local stdio adapter executable.

Caller-supplied bridge contract
-------------------------------
- **Executable**: ``executable`` must be an absolute path to a local regular file
  that is executable, not a symlink, owned by the current user or root, and has
  neither group/world write bits nor setuid/setgid bits. The executable is
  validated at registration and re-validated before each invocation.
- **Invocation**: the adapter is started directly with no shell and no command-line
  arguments (``argv == [executable]``) inside an empty temporary working directory,
  reusing ``agency.providers`` bounded process helpers.
- **Environment**: API keys and credential variables are stripped from the child
  environment; login state is accessible only via the allow-listed ``HOME`` and
  standard desktop session variables. There is no fallback to any other provider
  or paid API.
- **Request (stdin)**: one UTF-8 JSON line containing::

      {"request_id": "<opaque-hex-id>", "prompt": "<text>", "timeout": <int>}\n

- **Response (stdout)**: a UTF-8 JSON object containing ``"request_id"`` (matching
  the request) and ``"text"`` (a non-empty string within ``MAX_OUTPUT_BYTES``)::

      {"request_id": "<opaque-hex-id>", "text": "<reply>"}

Any unapproved registration, unsafe path/ownership/mode, symlink, non-zero exit,
timeout, oversized output, or malformed/mismatched JSON response raises
``ProviderError``.
"""
import json
import os
import secrets
import stat
import tempfile

from . import providers
from .providers import ProviderError

__all__ = ["register_bridge"]

_UNSAFE_MODE_BITS = stat.S_IWGRP | stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID


def _validate_executable(executable: str | os.PathLike[str]) -> str:
    """Verify that executable is a trusted, absolute, local, non-symlink file."""
    if isinstance(executable, os.PathLike):
        path = os.fspath(executable)
    else:
        path = executable
    if type(path) is not str or not path or "\0" in path or not os.path.isabs(path):
        raise ProviderError("bridge executable must be an absolute local path")
    try:
        st = os.lstat(path)
    except OSError:
        raise ProviderError("bridge executable is not accessible") from None
    if stat.S_ISLNK(st.st_mode):
        raise ProviderError("bridge executable must not be a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise ProviderError("bridge executable must be a regular file")
    if st.st_uid not in (os.geteuid(), 0):
        raise ProviderError("bridge executable has untrusted ownership")
    if st.st_mode & _UNSAFE_MODE_BITS:
        raise ProviderError("bridge executable has unsafe permissions")
    if not (st.st_mode & stat.S_IXUSR) or not os.access(path, os.X_OK):
        raise ProviderError("bridge executable is not executable")
    return path


def _parse_response(name: str, output: str, request_id: str) -> str:
    """Validate the adapter's JSON response and matching request_id."""
    try:
        body = json.loads(output)
    except ValueError:
        raise ProviderError(f"{name} returned output that is not JSON") from None
    if not isinstance(body, dict):
        raise ProviderError(f"{name} returned non-object JSON")
    if type(body.get("request_id")) is not str or body.get("request_id") != request_id:
        raise ProviderError(f"{name} returned mismatched request_id")
    text = body.get("text")
    if type(text) is not str or not text.strip():
        raise ProviderError(f"{name} returned no text")
    return text


def register_bridge(
    name: str,
    executable: str | os.PathLike[str],
    *,
    approve: bool = False,
) -> None:
    """Register a caller-supplied, approved local stdio adapter under ``name``.

    Requires ``approve=True`` and an absolute, trusted, non-symlink executable.
    Registers via ``agency.providers.register_model`` and executes the adapter
    using ``agency.providers`` bounded process helpers with no shell or arguments.
    """
    if approve is not True:
        raise ProviderError("bridge registration requires approve=True")
    exe_path = _validate_executable(executable)

    def _run_bridge(prompt: str, timeout: int) -> str:
        verified = _validate_executable(exe_path)
        request_id = secrets.token_hex(16)
        request_line = (
            json.dumps(
                {"request_id": request_id, "prompt": prompt, "timeout": timeout},
                ensure_ascii=False,
            )
            + "\n"
        )
        with tempfile.TemporaryDirectory(prefix="agency-bridge-") as scratch:
            work = os.path.join(scratch, "work")
            os.mkdir(work, 0o700)
            output = providers._run_cli(name, [verified], request_line, work, timeout)
        return _parse_response(name, output, request_id)

    providers.register_model(name, _run_bridge)
