import json


def orders(root):
    saved = root / "receiver.json"
    return json.loads(saved.read_text()) if saved.exists() else []


def lookup(root, key):
    return next((order["id"] for order in orders(root) if order["key"] == key), None)


def accept(root, key):
    unavailable = root / "refuse-once"
    if unavailable.exists():
        unavailable.unlink()
        raise SystemExit(75)
    saved = orders(root)
    order_id = len(saved) + 1
    saved.append({"key": key, "id": order_id})
    (root / "receiver.json").write_text(json.dumps(saved))
    return order_id
