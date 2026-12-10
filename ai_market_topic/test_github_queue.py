import json,unittest
from unittest.mock import patch
from . import github_queue as q

def row(n,code):
    day="2026-12-10"
    return {"number":n,"title":q.PREFIX+day+":"+code,"body":json.dumps({"stock_id":code,"stock_name":"測試","signal_date":day})}

class QueueTests(unittest.TestCase):
    def test_preview_order_and_duplicate(self):
        with patch.dict("os.environ",{"AI_MARKET_TOPIC_SEND_ENABLED":"0"}), patch.object(q,"pending",return_value=[row(1,"2330"),row(2,"2330"),row(3,"2603")]), patch.object(q,"research_stock",return_value={"clean":{"core_topics":[1]}}) as research, patch.object(q,"close") as close:
            q.main()
            self.assertEqual([c.args[0] for c in research.call_args_list],["2330","2603"])
            close.assert_not_called()
    def test_failure_isolated(self):
        with patch.dict("os.environ",{"AI_MARKET_TOPIC_SEND_ENABLED":"0"}), patch.object(q,"pending",return_value=[row(1,"2330"),row(2,"2603")]), patch.object(q,"research_stock",side_effect=[RuntimeError("test"),{"clean":{"core_topics":[1]}}]) as research:
            q.main()
            self.assertEqual(research.call_count,2)
