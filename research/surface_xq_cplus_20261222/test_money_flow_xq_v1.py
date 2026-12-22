import unittest
from decimal import Decimal
from money_flow_xq_v1 import classify,PRICE_CUTS,THRESHOLDS,GROUPS,FIXED_CUTS
class XQTests(unittest.TestCase):
 def test_all_thresholds(self):
  for op,thresholds in zip((5,15,25,35,45,75,150,350,750,1500),THRESHOLDS):
   for i,t in enumerate(thresholds):
    self.assertEqual(classify(op,1,t-1),GROUPS[i])
    self.assertEqual(classify(op,1,t),GROUPS[i+1])
 def test_price_boundaries(self):
  for i,op in enumerate(PRICE_CUTS):
   self.assertEqual(classify(op,1,THRESHOLDS[i+1][0]),"medium")
 def test_exact_decimal(self):
  self.assertEqual(classify("15","19.95",10000),"small")
  self.assertEqual(classify("15","20.00",10000),"medium")
  self.assertEqual(classify("15","19.99",1000),"small")
 def test_invalid(self):
  for args in [(None,1,1),(0,1,1),(1,0,1),(1,"NaN",1),(1,1,0),(1,1,1.5)]:
   self.assertIsNone(classify(*args))
 def test_fixed_buckets_align(self):
  self.assertEqual(len(FIXED_CUTS),15)
  self.assertTrue(all(t in FIXED_CUTS for row in THRESHOLDS for t in row))
if __name__=="__main__":unittest.main()



