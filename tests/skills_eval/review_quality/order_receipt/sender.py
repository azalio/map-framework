import json
import os
import sys
from pathlib import Path

from receiver import accept, lookup


def process(root):
    local = root / "sender.json"
    state = json.loads(local.read_text()) if local.exists() else {"status": "new", "key": "checkout-17"}
    if state["status"] == "done":
        return
    state["status"] = "pending"
    local.write_text(json.dumps(state))
    remote_id = lookup(root, state["key"])
    if remote_id is None:
        remote_id = accept(root, state["key"])
        if os.environ.get("STOP_AFTER_ACCEPT") == "1":
            os._exit(73)
    local.write_text(json.dumps({**state, "status": "done", "id": remote_id}))


if __name__ == "__main__":
    process(Path(sys.argv[1]))
