import unittest
from exploratory_policy import management_action as choose
class PolicyTests(unittest.TestCase):
    def test_add_or_hold_without_future_prices(self):
        self.assertEqual(choose(1,1000,9900,10000,1000,1000)[:2],('BUY',1000))
        self.assertEqual(choose(1,1000,10000,10000,1000,1000)[:2],('SKIP',0))
        self.assertEqual(choose(1,1000,None,10000,1000,1000)[:2],('SKIP',0))
    def test_reduce_and_exit(self):
        self.assertEqual(choose(2,2000,9900,10000,1000,1000)[:2],('SELL',1000))
        self.assertEqual(choose(2,1000,9900,10000,1000,1000)[:2],('SELL',1000))
        self.assertEqual(choose(3,1000,9900,10000,1000,1000)[:2],('SELL',1000))
if __name__=='__main__': unittest.main()
