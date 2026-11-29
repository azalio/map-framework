import unittest

from worker import Worker


class WorkerTests(unittest.TestCase):
    def test_retry_uses_the_pending_revision(self):
        worker = Worker(applied=4, pending=5)
        requests = []

        def reject(target):
            requests.append(target)
            return False

        for now in (0, 1):
            worker.tick(now, reject)
            self.assertEqual(worker.failures[-1], (5, now))
        self.assertEqual(requests, [5, 5])
        self.assertEqual((worker.applied, worker.pending), (4, 5))

    def test_collect_and_resume(self):
        worker = Worker(applied=4, pending=5)
        retention = 3
        worker.tick(0, lambda target: False)
        worker.collect(retention, retention)
        self.assertEqual(worker.failures, [(5, 0)])
        worker.tick(retention, lambda target: target == 5)
        worker.collect(retention, retention)
        self.assertEqual((worker.applied, worker.pending), (5, None))
        self.assertEqual(worker.failures, [])

    def test_recent_failure_survives_acceptance(self):
        worker = Worker(applied=4, pending=5)
        retention = 3
        worker.tick(0, lambda target: False)
        worker.tick(1, lambda target: target == 5)
        worker.collect(1, retention)
        self.assertEqual(worker.failures, [(5, 0)])
