"""Execute deterministic waves of explicitly selected local callables."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Callable, Mapping


class PlanError(ValueError):
    """A plan failed validation before dispatch."""


class Retry(Exception):
    """A trusted, side-effect-free worker signals a safely retryable failure."""


@dataclass(frozen=True)
class Work:
    id: str
    role: str
    skill: str
    guide: str
    inputs: Mapping[str, str]
    attempt: int


Worker = Callable[[Work], str]


@dataclass(frozen=True)
class Scope:
    """Host-approved task bindings. A plan cannot provide its own scope."""
    role: str
    skill: str
    worker: str
    context: tuple[str, ...]
    output: str
    attempts: int

    @classmethod
    def for_task(cls, task):
        return cls(task["role"], task["skill"], task["worker"], tuple(task["context"]),
                   task["output"], task.get("attempts", 1))


def compose(work: Work) -> str:
    return "\n".join(work.inputs.values())


DEFAULTS = {"compose": compose, "uppercase": lambda work: compose(work).upper()}


def require(ok, detail):
    if not ok:
        raise PlanError(detail)


def exact(obj, fields, label, optional=()):
    require(type(obj) is dict, f"{label} must be an object")
    missing, unknown = set(fields) - obj.keys(), obj.keys() - set(fields) - set(optional)
    require(not missing, f"{label} missing fields {sorted(missing)}")
    require(not unknown, f"{label} unknown fields {sorted(unknown)}")


def name(value, label, *, versioned=False):
    suffix = r"@[1-9][0-9]{0,5}" if versioned else ""
    require(type(value) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}" + suffix, value),
            f"{label} must be a short identifier" + (" with @version" if versioned else ""))


def count(value, limit, label):
    require(type(value) is int and 1 <= value <= limit, f"{label} must be 1..{limit}")


def valid_unicode(value):
    """JSON allows lone UTF-16 surrogates which cannot be written as UTF-8."""
    return re.search(r"[\ud800-\udfff]", value) is None


def validate(plan):
    """Check the entire plan before workers see any input."""
    exact(plan, ("scenario", "slots", "max_steps", "inputs", "guides", "tasks"), "plan")
    name(plan["scenario"], "scenario")
    count(plan["slots"], 32, "slots")
    count(plan["max_steps"], 256, "max_steps")
    for field in ("inputs", "guides"):
        require(type(plan[field]) is dict, f"{field} must be an object")
        for key, text in plan[field].items():
            name(key, field, versioned=field == "guides")
            require(type(text) is str and 0 < len(text) <= 65536, f"invalid text for {key}")
            require(valid_unicode(text), f"invalid Unicode in {field}.{key}")

    tasks = plan["tasks"]
    require(type(tasks) is list and 1 <= len(tasks) <= 256, "expected 1..256 tasks")
    waves, writers, ids = {}, {}, {}
    fields = ("id", "role", "skill", "worker", "output", "context", "depends_on", "step")
    for i, task in enumerate(tasks, 1):
        exact(task, fields, f"task {i}", optional=("attempts",))
        step = task["step"]
        count(step, 256, f"task {i} step")
        label = f"step {step}"
        require(step <= plan["max_steps"], f"{label} exceeds step limit")
        for field in fields[:5]:
            name(task[field], f"{label} {field}", versioned=field == "skill")
        count(task.get("attempts", 1), 8, f"{label} attempts")
        for field in ("context", "depends_on"):
            values = task[field]
            require(type(values) is list, f"{label} {field} must be a list")
            for item in values:
                name(item, f"{label} {field}")
            require(len(values) == len(set(values)), f"{label} duplicate {field}")
        out, key = task["output"], task["id"]
        require(key not in ids, f"{label} duplicate task {key}")
        require(out not in writers and out not in plan["inputs"],
                f"{label} single writer rule for {out}. Give each writer its own output.")
        ids[key], writers[out] = step, key
        waves.setdefault(step, []).append(task)
    for task in tasks:
        step = task["step"]
        for dep in task["depends_on"]:
            require(dep in ids and ids[dep] < step, f"step {step} dependency {dep} must finish first")
        for item in task["context"]:
            require(item not in writers or writers[item] in task["depends_on"],
                    f"step {step} declare dependency on writer of {item}")
    for step, wave in waves.items():
        require(len(wave) <= plan["slots"], f"step {step} exceeds slot limit {plan['slots']}")
    return waves


def invoke(task, worker, guide, inputs):
    events = []
    for number in range(1, task.get("attempts", 1) + 1):
        work = Work(task["id"], task["role"], task["skill"], guide, inputs, number)
        try:
            value = worker(work)
        except Retry:
            if number < task.get("attempts", 1):
                events.append(("retry", f"safe retry after attempt {number}"))
                continue
            return events, None, "attempt budget exhausted"
        except Exception:
            return events, None, "worker raised an exception. Check local worker code."
        if type(value) is not str or not value.strip() or len(value) > 65536:
            return events, None, "missing or invalid output artifact"
        if not valid_unicode(value):
            return events, None, "invalid Unicode in output artifact"
        return events, value, task["output"]
    raise AssertionError("empty attempt budget")


def run(plan: dict, workers: Mapping[str, Worker] | None = None, *,
        grants=None, revoked=(), scopes: Mapping[str, Scope] | None = None) -> dict:
    """Run trusted functions in threads. Never import or execute code named by a plan."""
    plan = deepcopy(plan)
    waves = validate(plan)
    bindings = None if scopes is None else dict(scopes)
    registry = dict(DEFAULTS if workers is None else workers)
    allowed = set(DEFAULTS) if workers is None and grants is None else set(grants or ())
    denied_guides = set(revoked)
    outputs, states, events, tasks = {}, {}, [], []

    def record(task, kind, detail):
        events.append(dict(seq=len(events) + 1, step=task["step"], task=task["id"],
                           kind=kind, detail=detail))

    with ThreadPoolExecutor(max_workers=plan["slots"]) as pool:
        for step in sorted(waves):
            pending = []
            for t in waves[step]:
                tasks.append(dict(t))
                key, worker, skill = t["id"], t["worker"], t["skill"]
                absent = [n for n in t["context"] if n not in plan["inputs"] and n not in outputs]
                blocked = [n for n in t["depends_on"] if states[n] != "complete"]
                if bindings is not None and bindings.get(key) != Scope.for_task(t):
                    state, detail = "denied", "assignment differs from the approved task scope"
                elif worker not in allowed or worker not in registry:
                    state, detail = "denied", f"worker {worker} is unavailable or lacks permission"
                elif skill in denied_guides or skill not in plan["guides"]:
                    state, detail = "paused", f"missing or revoked guide {skill}"
                elif blocked or absent:
                    state = "paused"
                    detail = "waiting for " + ", ".join(blocked or absent)
                else:
                    context = {n: outputs[n] if n in outputs else plan["inputs"][n]
                               for n in t["context"]}
                    record(t, "start", f"{t['role']} using {skill}")
                    pending.append((t, pool.submit(invoke, t, registry[worker],
                                                   plan["guides"][skill], MappingProxyType(context))))
                    continue
                states[key] = state
                record(t, state, detail)
            # Commit a wave in plan order, independent of wall-clock completion order.
            for t, future in pending:
                retries, value, detail = future.result()
                for kind, reason in retries:
                    record(t, kind, reason)
                if value is not None:
                    outputs[t["output"]] = value
                states[t["id"]] = "complete" if value is not None else "failed"
                record(t, states[t["id"]], detail)
    for task in tasks:
        task["status"] = states[task["id"]]
    status = next(s for s in ("failed", "denied", "paused", "complete") if s in states.values())
    return dict(schema=1, scenario=plan["scenario"], mode="local workers",
                tasks=tasks, events=events, outputs=outputs,
                summary=dict(status=status, steps=len(waves), slots=plan["slots"]))
