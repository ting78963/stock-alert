import unittest
import os
from pathlib import Path
import subprocess
import sys
from money_flow_relay_smoke_v1 import fixture, run
from money_flow_mailbox_v1 import Mailbox, SMOKE_ID
from money_flow_signal_archive_v1 import canonical

class SmokeTests(unittest.TestCase):
    def test_direct_script_help(self):
        script=Path(__file__).with_name('money_flow_relay_smoke_v1.py')
        env=dict(os.environ); env.pop('PYTHONPATH',None)
        result=subprocess.run([sys.executable,str(script),'--help'],env=env,
                              capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('--publisher-uid',result.stdout)

    def test_complete_relay_and_retry(self):
        rows={}
        def transport(role):
            def call(method,params,body=None):
                if method=="POST":
                    if role!="publisher":return 403,None
                    if body["transfer_id"] in rows:return 409,None
                    row={**body,"acked_at":None}; rows[row["transfer_id"]]=row
                    return 201,[row.copy()]
                wanted=params.get("transfer_id","")
                matched=[r for k,r in rows.items() if not wanted or
                         (wanted.startswith("eq.") and k==wanted[3:]) or
                         (wanted.startswith("neq.") and k!=wanted[4:])]
                if params.get("acked_at")=="is.null":
                    matched=[r for r in matched if r["acked_at"] is None]
                if method=="PATCH":
                    if role!="consumer":return 403,None
                    for r in matched:r["acked_at"]="2026-12-18T06:00:00Z"
                return 200,[r.copy() for r in matched[:int(params.get("limit",100))]]
            return Mailbox(call)
        pub,con=transport("publisher"),transport("consumer")
        log=[]
        run(pub,con,log.append)
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[SMOKE_ID]["acked_at"])
        self.assertIn("RELAY_SMOKE_PASS",log[-1])
        run(pub,con,log.append)
        self.assertEqual(len(rows),1)

    def test_normal_pull_blocks_smoke(self):
        env=fixture()
        row={"transfer_id":SMOKE_ID,"digest":env["digest"],"envelope":canonical(env),"acked_at":None}
        with self.assertRaisesRegex(ValueError,"isolated smoke"):
            Mailbox(lambda *a:(200,[row])).fetch()
