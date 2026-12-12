from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit,parse_qs
import json
from . import oauth_acceptance as a

class ProbeTest(TestCase):
    def test_desktop_oauth_requests_pkce_and_one_scope(self):
        captured={}
        class Bound:
            server_port=43210
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def handle_request(self):
                self.callback.do_GET()
            def __init__(self,addr,cb):
                assert addr==("127.0.0.1",0)
                class Simulated(cb):
                    def __init__(self):pass
                    def send_response(self,*_):pass
                    def send_header(self,*_):pass
                    def end_headers(self):pass
                import io
                self.callback=Simulated()
                self.callback.wfile=io.BytesIO()
                captured["callback"]=self.callback
        def consent(url):
            q=parse_qs(urlsplit(url).query)
            self.assertEqual(q["scope"],[a.SCOPE])
            self.assertEqual(q["access_type"],["offline"])
            self.assertEqual(q["prompt"],["consent"])
            self.assertEqual(q["code_challenge_method"],["S256"])
            captured["callback"].path="/?state="+q["state"][0]+"&code=dummy"
            return True
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/"client.json"
            p.write_text(json.dumps({"installed":{"client_id":"unit.apps.googleusercontent.com","client_secret":"unit"}}))
            with (patch.object(a,"HTTPServer",Bound),patch.object(a.webbrowser,"open",consent),
                  patch.object(a,"request",return_value={"scope":a.SCOPE,"refresh_token":"dummy"}) as post):
                got=a.verify(p,"unit@gmail.com")
                self.assertEqual(got["refresh_token"],"dummy")
                self.assertIn("code_verifier=",post.call_args.args[1].decode())
                post.return_value["refresh_token_expires_in"]=604800
                with self.assertRaises(RuntimeError):a.verify(p,"unit@gmail.com")
