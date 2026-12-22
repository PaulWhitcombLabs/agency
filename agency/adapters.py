"""Optional, synchronous adapter contracts for offline extension tests."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from threading import Lock
from typing import Callable


CATEGORIES = ("model", "team_chat", "local_worker", "cloud_worker", "git", "release")


@dataclass(frozen=True)
class Adapter:
    category: str
    adapter_id: str
    operations: tuple[str, ...]
    destinations: tuple[str, ...]
    fn: Callable[[bytes], object]


@dataclass(frozen=True)
class Consent:
    nonce: str
    category: str
    adapter_id: str
    operation: str
    destination: str
    payload_digest: str

    @classmethod
    def for_bytes(cls, nonce, category, adapter_id, operation, destination, payload):
        if type(payload) is not bytes:
            raise TypeError("expected immutable bytes")
        return cls(nonce, category, adapter_id, operation, destination, sha256(payload).hexdigest())


class Registry:
    """In-memory consent and evidence for a single supervised simulation."""

    def __init__(self, adapters=()):
        self._adapters = {}
        self._consent = {}
        self._used = set()
        self._lock = Lock()
        self.evidence = []
        for a in adapters:
            key = (a.category, a.adapter_id)
            if (a.category not in CATEGORIES or key in self._adapters or not callable(a.fn)
                    or type(a.operations) is not tuple or type(a.destinations) is not tuple
                    or not all(type(s) is str and s.strip()
                               for s in (a.adapter_id, *a.operations, *a.destinations))):
                raise ValueError("invalid or duplicate adapter")
            self._adapters[key] = a

    def discover(self):
        return {kind: {key: a.operations for (category, key), a in self._adapters.items()
                       if category == kind} or "unavailable" for kind in CATEGORIES}

    def record(self, approval: Consent):
        """Only the trusted host supplies affirmative decisions, never a job file."""
        if not isinstance(approval, Consent) or not all(
                type(value) is str and value.strip() for value in asdict(approval).values()):
            raise ValueError("invalid consent")
        with self._lock:
            if approval.nonce in self._consent:
                raise ValueError("repeated consent")
            self._consent[approval.nonce] = approval

    def call(self, category, adapter_id, operation, destination, payload, nonce):
        """Consume exact consent before handing immutable bytes to an offline fixture."""
        want = Consent.for_bytes(nonce, category, adapter_id, operation, destination, payload)
        adapter = self._adapters.get((category, adapter_id))

        def report(status, transferred):
            evidence = dict(**asdict(want), status=status, bytes_handed_off=transferred,
                            mode="simulation", live_verified=False)
            self.evidence.append(evidence.copy())
            return evidence

        if adapter is None or operation not in adapter.operations:
            return report("unsupported", 0)
        with self._lock:
            if (destination not in adapter.destinations or nonce in self._used
                    or self._consent.get(nonce) != want):
                return report("denied", 0)
            self._used.add(nonce)
        try:
            adapter.fn(payload)
        except Exception:
            return report("unresolved", len(payload))
        return report("called", len(payload))
