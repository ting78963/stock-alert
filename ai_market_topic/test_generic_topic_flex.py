import unittest,json
from generic_topic_flex import adapt,build_flex,FIELDS
class TestGeneric(unittest.TestCase):
    def fixture(self,name,detail):
        items=[dict(title=name,snippet=detail,source="測試來源",evidence_kind="recent_news",url="https://example.com/test")]
        raw={k:[] for k in FIELDS}
        raw["core_topics"]=[dict(name=name,evidence_ids=[1])]
        raw["industry_applications"]=[dict(name=name,detail=detail,evidence_ids=[1])]
        return raw,items
    def test_industries(self):
        for code,company,name,detail in [("2330","半導體測試","封裝","封裝設備驗證"),("1519","電力測試","變壓器","供貨合約"),("6472","生技測試","藥物","臨床試驗"),("2603","航運測試","航線","貨櫃運輸")]:
            with self.subTest(code=code):
                raw,items=self.fixture(name,detail)
                clean,issues=adapt(raw,items)
                self.assertEqual(issues,[])
                card=build_flex(code,company,"","12/10 10:56",clean,items)
                s=json.dumps(card,ensure_ascii=False)
                for value in (code,company,name,detail,"#F0F2F5","https://example.com/test"): self.assertIn(value,s)
                self.assertNotIn("凌華",s)
    def test_empty(self):
        clean,issues=adapt({k:[] for k in FIELDS},[])
        self.assertEqual(issues,[])
        self.assertIn("目前無足夠",json.dumps(build_flex("0000","測試","","12/10",clean,[]),ensure_ascii=False))
    def test_bad_reference(self):
        raw,items=self.fixture("設備","設備驗證")
        raw["core_topics"][0]["evidence_ids"]=[2]
        clean,issues=adapt(raw,items)
        self.assertFalse(clean["core_topics"])
        self.assertTrue(issues)
    def test_bad_number(self):
        raw,items=self.fixture("設備","設備驗證")
        raw["recent_catalysts"]=[dict(detail="營收99億元",evidence_ids=[1])]
        clean,issues=adapt(raw,items)
        self.assertFalse(clean["recent_catalysts"])
        self.assertTrue(issues)
    def test_old_background_not_recent(self):
        raw,items=self.fixture("設備","設備驗證")
        items[0]["evidence_kind"]="official_background"
        raw["recent_catalysts"]=[dict(detail="設備驗證",evidence_ids=[1])]
        clean,issues=adapt(raw,items)
        self.assertFalse(clean["recent_catalysts"])
        self.assertIn("recent_catalysts:not_recent_news",issues)
        self.assertTrue(clean["industry_applications"])
    def test_recent_metric(self):
        raw,items=self.fixture("設備","設備驗證，營收3億元")
        raw["recent_catalysts"]=[dict(detail="營收3億元",evidence_ids=[1],metrics=[dict(label="營收",value="3億元",note="營收",evidence_ids=[1])])]
        clean,issues=adapt(raw,items)
        self.assertEqual(issues,[])
        self.assertEqual(len(clean["recent_catalysts"][0]["metrics"]),1)
    def test_duplicate(self):
        raw,items=self.fixture("設備","設備驗證")
        raw["core_topics"]*=2
        clean,issues=adapt(raw,items)
        self.assertEqual(len(clean["core_topics"]),1)
if __name__=="__main__": unittest.main()
