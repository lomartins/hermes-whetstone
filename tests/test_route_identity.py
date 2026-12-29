import unittest
from whetstone.improver.executors import Execution, route_identity
class RouteTest(unittest.TestCase):
 def test_pinned_only_and_provenance(self):
    def call(p,m='unverified'):return Execution(p,m,'{}','','',0,1)
    self.assertEqual(route_identity(call('opencode'),'opencode-go/glm-5',{'opencode-go/glm-5':'zai'}),('zai','opencode-go/glm-5','requested'))
    self.assertIsNone(route_identity(call('opencode','claude-5'),'opencode-go/glm-5',{'opencode-go/glm-5':'zai'}));self.assertIsNone(route_identity(call('opencode'),'another/glm-5',{'another/glm-5':'zai'}))
    self.assertEqual(route_identity(call('codex'),'model-a',{}),('openai','model-a','requested'))
