"""Local entry point. JSON plans cannot select paths, shell commands or imports."""
import argparse
import json
import os
from pathlib import Path
import sys

from . import PlanError, __version__, run, sample
from .preparation import replay
from .messages import walkthrough
from .delivery import simulate


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PlanError("duplicate JSON field")
    return obj


def read_plan(path):
    with path.open("rb") as source:
        data = source.read(1_048_577)
    if len(data) > 1_048_576:
        raise PlanError("plan must be at most 1 MiB")
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def demo():
    plan = sample()
    initial = run(plan)
    plan["inputs"]["fields"] = "Message"
    final = run(plan)
    final["mode"] = "Offline simulation with scripted workers. No live coordination."
    final["initial"] = initial
    final["correction"] = replay()
    final["messages"] = walkthrough()
    final["delivery"] = simulate(final["correction"])
    events = initial["events"] + final["events"]
    for seq, event in enumerate(events, 1):
        event["seq"] = seq
    final["events"] = events
    return final


def render(trace):
    print(f"Agency {__version__}   {trace['scenario']}   {trace['mode']}")
    if "initial" in trace:
        print("The field list is missing. Watch the sign-in task continue.")
    print()
    for event in trace["events"]:
        if "initial" in trace and event["seq"] == len(trace["initial"]["events"]) + 1:
            print("\nThe demo script adds Message. Start a fresh run.")
        print(f"  {event['step']:>2}   {event['task']:<12} {event['kind']:<10} {event['detail']}")
    print(f"\nResult    {trace['summary']['status']}    {trace['summary']['slots']} slots")
    if "initial" in trace:
        print("\nScripted correction    Please enter a message.")
        for attempt in trace["correction"]["attempts"]:
            print(f"  {attempt['skill']}    {attempt['placement']}    sign-in required")
        recovery = trace["messages"]["recovered"]
        print(f"Simulated chat    original {recovery['original']} {recovery['post']}"
              f"    {recovery['retries']} retries")
        delivery = trace["delivery"]
        print(f"Simulated delivery    branch v{delivery['branch'].get('version', '?')}"
              f"    active v{delivery['active']['version']}    activation {delivery['activation']}")
        print("Try changing a shared output name. Each output needs its own writer.")
    else:
        print(json.dumps(trace["outputs"], indent=2, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m agency")
    parser.add_argument("--version", action="version", version=f"agency {__version__}")
    choices = parser.add_subparsers(dest="command", required=True)
    browser_run = choices.add_parser("showcase", help="measure the local form in a real browser")
    browser_run.add_argument("--out", type=Path, required=True, help="new or empty report directory")
    browser_run.add_argument("--browser", help="absolute path to a trusted Chrome or Chromium")
    browser_run.add_argument("--json", action="store_true", help="emit the measurement report")
    modes = {"demo": "follow a scripted support-form correction without a browser",
             "run": "execute a JSON plan with built-in local workers"}
    for command, description in modes.items():
        sub = choices.add_parser(command, help=description, description=description)
        sub.add_argument("--json", action="store_true", help="emit a replayable trace")
        if command == "run":
            sub.add_argument("plan", type=Path, help="UTF-8 JSON plan, for example examples/card.json")
    args = parser.parse_args(argv)
    try:
        if args.command == "showcase":
            from .showcase import run as measure
            trace = demo()
            result = measure(output_dir=args.out, trace=trace, browser=args.browser)
            index = args.out / result["index"]
            if not index.is_file():
                raise RuntimeError("browser report unavailable")
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=True, sort_keys=True))
            else:
                print("Measured locally in a browser with a loopback receiver.")
                print("Worker replies, review, delivery and activation are simulated.")
                print("Open", index.resolve().as_uri())
            return 0
        trace = demo() if args.command == "demo" else run(read_plan(args.plan))
        if args.json:
            print(json.dumps(trace, ensure_ascii=True, sort_keys=True, indent=2))
        else:
            render(trace)
        return 0 if trace["summary"]["status"] == "complete" else 1
    except (OSError, ValueError, RecursionError, RuntimeError) as exc:
        detail = str(exc)
        if isinstance(exc, OSError):
            # The exception text can carry file names, so describe the error number only.
            reason = os.strerror(exc.errno) if exc.errno is not None else "operating system error"
            detail = f"File or output operation failed: {reason}."
        print(f"Stopped. {detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
