"""Offline, read-only feature readiness diagnostics for agency."""
import argparse
import json
import os
import shutil
import sys
from typing import Any, Callable, Optional, Sequence

from . import providers

READY = "ready"
LIMITED = "limited"
UNAVAILABLE = "unavailable"

EXIT_READY = 0
EXIT_INCOMPLETE = 1
EXIT_UNUSABLE = 2

MINIMUM_PYTHON = (3, 10)
PROVIDER_CLIS: dict[str, str] = {
    name: cli.executable for name, cli in providers._CLIS.items()
}
BROWSERS: tuple[str, ...] = ("google-chrome", "chromium", "chromium-browser")

_SCOPE = (
    "PATH lookup only. No tool was run; sign-in, network, and repository state "
    "were not checked."
)


def _running_version() -> tuple[int, int]:
    """Return the active Python interpreter (major, minor) version."""
    return (sys.version_info.major, sys.version_info.minor)


def _feature(
    name: str,
    status: str,
    *,
    needs: Optional[list[str]] = None,
    next_steps: Optional[list[str]] = None,
    notes: Optional[list[str]] = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "needs": list(needs or ()),
        "next": list(next_steps or ()),
        "notes": list(notes or ()),
    }


def diagnose(
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
    version: Optional[tuple[int, ...]] = None,
    posix: Optional[bool] = None,
) -> dict[str, Any]:
    """Inspect Python version, OS family, and PATH tool availability without running tools."""
    lookup = shutil.which if which is None else which
    py_ver = _running_version() if version is None else (int(version[0]), int(version[1]))
    is_posix = (os.name == "posix") if posix is None else bool(posix)

    python_ok = py_ver >= MINIMUM_PYTHON
    python_info = {
        "version": f"{py_ver[0]}.{py_ver[1]}",
        "minimum": f"{MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}",
        "ok": python_ok,
    }

    has_git = bool(lookup("git"))
    has_gh = bool(lookup("gh"))
    provider_exes = {exe: bool(lookup(exe)) for exe in PROVIDER_CLIS.values()}
    browser_hits = [bool(lookup(name)) for name in BROWSERS]
    has_browser = any(browser_hits)

    tools: dict[str, bool] = {
        "git": has_git,
        "gh": has_gh,
        **provider_exes,
        "browser": has_browser,
    }
    provider_status: dict[str, bool] = {
        name: provider_exes[exe] for name, exe in PROVIDER_CLIS.items()
    }

    features = _evaluate_features(
        python_ok=python_ok,
        is_posix=is_posix,
        has_git=has_git,
        has_gh=has_gh,
        provider_count=sum(provider_status.values()),
        has_browser=has_browser,
    )

    ready = python_ok
    complete = all(item["status"] == READY for item in features)

    return {
        "python": python_info,
        "posix": is_posix,
        "tools": tools,
        "providers": provider_status,
        "scope": _SCOPE,
        "ready": ready,
        "complete": complete,
        "features": features,
    }


def _evaluate_features(
    *,
    python_ok: bool,
    is_posix: bool,
    has_git: bool,
    has_gh: bool,
    provider_count: int,
    has_browser: bool,
) -> list[dict[str, Any]]:
    if not python_ok:
        min_ver = f"{MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}"
        needs = [f"Python {min_ver} or newer"]
        next_steps = [f"Install Python {min_ver} or newer and run with that interpreter."]
        return [
            _feature(name, UNAVAILABLE, needs=needs, next_steps=next_steps)
            for name in ("offline", "live", "develop", "pull", "landing", "showcase")
        ]

    provider_list = " or ".join(PROVIDER_CLIS.values())
    provider_need = f"a provider CLI ({provider_list})"

    # offline
    offline = _feature("offline", READY)

    # live
    live_needs: list[str] = []
    live_next: list[str] = []
    if not is_posix:
        live_needs.append("a POSIX system")
        live_next.append("Run on a POSIX system to use live provider CLIs.")
    if provider_count == 0:
        live_needs.append(provider_need)
        live_next.append(f"Install a provider CLI ({provider_list}) on PATH.")
    live = _feature(
        "live",
        UNAVAILABLE if live_needs else READY,
        needs=live_needs,
        next_steps=live_next,
        notes=["Provider sign-in and account access were not checked."],
    )

    # develop
    dev_needs: list[str] = []
    dev_next: list[str] = []
    if not is_posix:
        dev_needs.append("a POSIX system")
        dev_next.append("Run on a POSIX system to use reviewed patch development.")
    if not has_git:
        dev_needs.append("git")
        dev_next.append("Install git on PATH.")
    if provider_count == 0:
        dev_needs.append(provider_need)
        dev_next.append(f"Install a provider CLI ({provider_list}) on PATH.")

    if dev_needs:
        dev_status = UNAVAILABLE
    elif provider_count == 1:
        dev_status = LIMITED
        dev_next.append(
            "Install a second provider CLI for independent review, or pass "
            "--replacement to use one provider."
        )
    else:
        dev_status = READY
    develop = _feature("develop", dev_status, needs=dev_needs, next_steps=dev_next)

    # pull
    pull_needs: list[str] = []
    pull_next: list[str] = []
    if not has_git:
        pull_needs.append("git")
        pull_next.append("Install git on PATH.")
    if not has_gh:
        pull_needs.append("gh")
        pull_next.append("Install gh (GitHub CLI) on PATH.")
    pull = _feature(
        "pull",
        UNAVAILABLE if pull_needs else READY,
        needs=pull_needs,
        next_steps=pull_next,
        notes=["GitHub CLI sign-in and repository access were not checked."],
    )

    # landing
    if not has_git:
        landing = _feature(
            "landing",
            UNAVAILABLE,
            needs=["git"],
            next_steps=["Install git on PATH."],
        )
    else:
        landing = _feature("landing", READY)

    # showcase
    if not is_posix:
        showcase = _feature(
            "showcase",
            UNAVAILABLE,
            needs=["a POSIX system"],
            next_steps=["Run on a POSIX system to use the browser showcase."],
        )
    elif not has_browser:
        showcase = _feature(
            "showcase",
            LIMITED,
            next_steps=[
                "Install Chrome or Chromium on PATH, or pass --browser with its executable path."
            ],
        )
    else:
        showcase = _feature("showcase", READY)

    return [offline, live, develop, pull, landing, showcase]


def exit_code(report: dict[str, Any], *, strict: bool = False) -> int:
    """Return 0 when ready, 1 when strict and incomplete, or 2 when unusable."""
    if not report["ready"]:
        return EXIT_UNUSABLE
    if strict and not report["complete"]:
        return EXIT_INCOMPLETE
    return EXIT_READY


def render(report: dict[str, Any]) -> str:
    """Render a plain-text, path-free diagnostic summary."""
    py = report["python"]
    py_state = "ok" if py["ok"] else "unsupported"
    os_label = "POSIX" if report["posix"] else "non-POSIX"
    tool_summary = ", ".join(
        f"{name} {'found' if present else 'missing'}"
        for name, present in report["tools"].items()
    )
    lines = [
        f"Python {py['version']} (minimum {py['minimum']}: {py_state}) | system: {os_label}",
        f"scope: {report['scope']}",
        f"tools: {tool_summary}",
        "",
    ]
    for item in report["features"]:
        lines.append(f"{item['name']}: {item['status']}")
        if item["needs"]:
            lines.append(f"  needs: {', '.join(item['needs'])}")
        for step in item["next"]:
            lines.append(f"  next: {step}")
        for note in item["notes"]:
            lines.append(f"  note: {note}")
    return "\n".join(lines)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> int:
    """CLI entry point for feature readiness diagnostics."""
    parser = argparse.ArgumentParser(
        prog="agency-doctor",
        description="Check Python version, OS, and PATH tool availability without running tools.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the diagnostic report as JSON.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with status 1 if any optional feature is not ready.",
    )
    args = parser.parse_args(argv)
    report = diagnose(which=which)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        print(render(report))
    return exit_code(report, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
