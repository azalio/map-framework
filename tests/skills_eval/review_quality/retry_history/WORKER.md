# Revision worker

One worker owns one resource. It starts with the last applied revision and one newer pending revision. On each tick it submits the pending revision to the dependency. A rejection leaves that revision pending. Acceptance applies it and ends the operation.

An operator can inspect the most recent rejection for a pending revision. Each failure record contains its target revision and timestamp. The collector can discard expired records once the target revision has been applied. The scheduler calls the worker and collector serially with monotonic timestamps. Retention is a positive interval in the same units.

Run the checks with `python3 -B -m unittest -v checks`.
