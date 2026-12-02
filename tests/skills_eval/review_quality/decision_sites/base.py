def _transition(status, reason):
    return status, reason


def _queue(row):
    status, reason = row
    return "submit" if status == "ready" or (status == "failed" and reason == "transient") else "hold"


def _label(row):
    status, reason = row
    return "available" if status == "ready" or (status == "failed" and reason == "transient") else "waiting"


def _start(row):
    status, reason = row
    return status == "ready" or (status == "failed" and reason == "transient")


def inspect_job(status, reason):
    row = _transition(status, reason)
    return _queue(row), _label(row), _start(row)
