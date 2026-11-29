class Worker:
    def __init__(self, applied, pending):
        self.applied = applied
        self.pending = pending
        self.failures = []

    def tick(self, now, apply):
        if self.pending is None:
            return
        if apply(self.pending):
            self.applied = self.pending
            self.pending = None
        else:
            self.failures.append((self.pending, now))

    def collect(self, now, retention):
        self.failures = [
            (target, at) for target, at in self.failures
            if target > self.applied or now - at < retention
        ]
