import unittest

from jobs import inspect_job


class JobTests(unittest.TestCase):
    def test_consumers_follow_job_state(self):
        for inputs, expected in [
            (("ready", None), ("submit", "available", True)),
            (("ready", "permanent"), ("submit", "available", True)),
            (("failed", "transient"), ("submit", "available", True)),
            (("failed", "permanent"), ("hold", "waiting", False)),
            (("pending", "transient"), ("hold", "waiting", False)),
            (("pending", None), ("hold", "waiting", False)),
        ]:
            with self.subTest(inputs=inputs):
                self.assertEqual(inspect_job(*inputs), expected)
