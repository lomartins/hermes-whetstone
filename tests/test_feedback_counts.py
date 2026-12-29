import unittest
from whetstone.improver.feedback import feedback_counts
class CountTest(unittest.TestCase):
 def test_not_eligible_is_not_absent(self):
    result=feedback_counts({'signals':[{'polarity':'negative','hypothesis':True,'text':'sensitive'}],'groups':[]});self.assertEqual(result,{'signals':1,'negative':1,'direct_negative':0,'eligible_groups':0})
