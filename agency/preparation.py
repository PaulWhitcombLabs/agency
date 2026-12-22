"""Scripted correction replay. This checks local outputs, not browser behavior."""
from dataclasses import asdict, dataclass
import hashlib
import json

from .engine import Work, require, run


HINT = "Please enter a message."


@dataclass(frozen=True)
class Guide:
    version: int
    placement: str
    hint: str = HINT
    sign_in_required: bool = True


def fingerprint(form) -> str:
    """Lowercase SHA-256 over the canonical form content. Raises on absent fields."""
    content = {name: form[name] for name in ("field", "hint", "placement", "sign_in_required")}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def source(version):
    return {1: Guide(1, "above form"), 2: Guide(2, "beside Message")}[version]


FIELD = "Message"


def expected(version) -> str:
    """Fingerprint derived from the version's own source guide, independent of any record."""
    guide = source(version)
    return fingerprint(dict(field=FIELD, hint=guide.hint, placement=guide.placement,
                            sign_in_required=guide.sign_in_required))


def build(work: Work) -> str:
    settings = json.loads(work.guide)
    return json.dumps({
        "field": work.inputs["field"],
        "hint": settings["hint"],
        "placement": settings["placement"],
        "sign_in_required": settings["sign_in_required"],
    }, sort_keys=True)


def replay(lookup=source) -> dict:
    """Resolve each assignment independently and keep separate evidence snapshots."""
    attempts, decisions = [], []
    for version, expected in enumerate(("above form", "beside Message"), 1):
        guide = lookup(version)
        require(isinstance(guide, Guide) and type(guide.version) is int
                and guide.version == version, "stale or missing guide lookup")
        skill = f"validation@{version}"
        plan = dict(scenario="correction", slots=1, max_steps=1,
                    inputs={"field": FIELD}, guides={skill: json.dumps(asdict(guide))},
                    tasks=[dict(id="layout", step=1, role="builder", skill=skill,
                                worker="render", output="form", context=["field"],
                                depends_on=[])])
        trace = run(plan, {"render": build}, grants={"render"})
        require(trace["summary"]["status"] == "complete", "correction worker failed")
        raw = trace["outputs"]["form"]
        observed = json.loads(raw)
        require(observed["hint"] == HINT, "hint wording changed")
        require(observed["sign_in_required"] is True, "sign-in rule weakened")
        require(observed["placement"] == expected, "wrong hint placement")
        revision = fingerprint(observed)
        attempts.append(dict(role="builder", skill=skill, version=version,
                             revision=revision, **observed))
        decisions.append(dict(version=version, revision=revision,
                              accepted=observed["placement"] == "beside Message"))
    return dict(active=asdict(guide), attempts=attempts, decisions=decisions,
                mode="scripted simulation")
