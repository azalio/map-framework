from enum import Enum, auto


class _Eligibility(Enum):
    WAIT = auto()
    RUN = auto()


def _transition(status, reason):
    if status == "ready" or (status == "failed" and reason == "transient"):
        return _Eligibility.RUN
    return _Eligibility.WAIT


def _queue(state):
    return "submit" if state is _Eligibility.RUN else "hold"


def _label(state):
    return "available" if state is _Eligibility.RUN else "waiting"


def _start(state):
    return state is _Eligibility.RUN


def inspect_job(status, reason):
    state = _transition(status, reason)
    return _queue(state), _label(state), _start(state)
