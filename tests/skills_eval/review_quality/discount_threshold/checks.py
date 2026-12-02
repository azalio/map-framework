import unittest

from checkout import line_total


class CheckoutTests(unittest.TestCase):
    def test_order_total(self):
        self.assertEqual(line_total(10, 100), 1000)
