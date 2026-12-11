import json
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/client"))
import collector as c


def row(kind, time, payload):
    return json.dumps({"type":kind,"timestamp":time,"payload":payload}).encode()+b"\n"


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        saved_dir = c.DATA_DIR
        c.DATA_DIR = Path(self.folder.name)
        self.addCleanup(setattr,c,"DATA_DIR",saved_dir)
        self.db = c.database()
        self.addCleanup(self.db.close)
        self.path = c.DATA_DIR/"sample.jsonl"
        self.t = 1796700000
        self.header = row("session_meta",self.t,{"id":"one","creator_account_id":"acct"})
        self.settings = {"since":self.t,"account":c.digest("acct")}
        self.n = {"input_tokens":100,"cached_input_tokens":70,"output_tokens":7,"total_tokens":107}
        self.limits = {"limit_id":"codex","primary":{"used_percent":5,"window_minutes":10080,"resets_at":self.t+1000}}
        self.modern = row("token_usage_record",self.t,{"response_id":"request-secret","thread_id":"one","usage": self.n})
        self.legacy = row("event_msg", self.t+2, {"type":"token_count","rate_limits":self.limits,"info":{"last_token_usage":self.n,"total_token_usage":self.n}})
    def scan(self,p=None):
        with self.db:c.scan_file(self.db,p or self.path,self.settings)
    def counts(self):
        return dict(self.db.execute("select kind,count(*) from outbox group by kind"))
    def test_duplicates_and_payload_allowlist(self):
        self.path.write_bytes(self.header+self.legacy+self.modern+self.modern+self.legacy)
        self.scan();self.scan()
        self.assertEqual(self.counts(),{"usage":1,"snapshots":1})
        data,=self.db.execute("select data from outbox where kind='usage'").fetchone()
        self.assertEqual(set(json.loads(data)),{"ts","id","input","output","cached"})
        self.assertNotIn("request-secret",data)

    def test_request_model_and_matched_turn_context(self):
        def req(key,turn,model=None):
            item={"response_id":key,"turn_id":turn,"usage":self.n}
            if model:
                item["model"]=model
            return row("token_usage_record",self.t,item)
        ctx=lambda turn,model:row("turn_context",self.t,{"turn_id":turn,"model":model,"cwd":"private"})
        self.path.write_bytes(self.header+ctx("a","gpt-6.2-astra")+ctx("b","gpt-6-luna")+
                              req("1","a")+req("2","b","openai/gpt-6.2-sol")+req("3","missing"))
        self.scan()
        with self.path.open("ab") as f:
            f.write(req("4","b")+req("5","b","private-company-deployment"))
        self.scan()
        models=[json.loads(row[0]).get("model") for row in self.db.execute("SELECT data FROM outbox ORDER BY rowid")]
        self.assertEqual(models,["gpt-6.2-astra","gpt-6.2-sol",None,"gpt-6-luna",None])

    def test_version_zero_replay_enriches_pending_row_and_resends_acknowledged_ids(self):
        ctx=row("turn_context",self.t,{"turn_id":"turn","model":"gpt-6.2-sol"})
        self.path.write_bytes(self.header+ctx+self.modern+self.modern.replace(b"request-secret",b"another"))
        self.scan()
        original=dict(self.db.execute("SELECT id,json_extract(data,'$.ts') FROM outbox"))
        self.db.execute("DELETE FROM outbox WHERE id=?",(c.digest("req:another"),))
        self.db.execute("UPDATE outbox SET data=json_remove(data,'$.model')")
        self.db.execute("PRAGMA user_version=0")
        self.db.commit()
        with c.database() as upgraded:
            self.assertEqual(upgraded.execute("SELECT count(*) FROM outbox").fetchone()[0],1)
        upgraded.close()
        self.scan()
        new=dict(self.db.execute("SELECT id,json_extract(data,'$.ts') FROM outbox"))
        self.assertEqual(new,original)
        self.assertEqual(self.db.execute("SELECT DISTINCT json_extract(data,'$.model') FROM outbox").fetchall(),[("gpt-6.2-sol",)])
        self.db.execute("DELETE FROM outbox")
        self.db.commit()
        with c.database() as upgraded:
            c.scan_file(upgraded,self.path,self.settings)
            self.assertEqual(upgraded.execute("SELECT count(*) FROM outbox").fetchone()[0],0)
        upgraded.close()
    def test_partial_tail_retries(self):
        self.path.write_bytes(self.header+self.modern[:-2])
        self.scan();self.assertEqual(self.counts(),{})
        with self.path.open("ab") as f:f.write(self.modern[-2:]+self.legacy)
        self.scan()
        self.assertEqual(self.counts(),{"usage":1,"snapshots":1})
    def test_changing_limits_without_new_usage(self):
        self.path.write_bytes(self.header+self.legacy+self.legacy)
        self.scan()
        with self.path.open("ab") as f:f.write(self.legacy.replace(str(self.t+2).encode(),str(self.t+3).encode()))
        self.scan()
        self.assertEqual(self.counts(),{"usage":1,"snapshots":2})
    def test_wrong_account_and_beginning_filter(self):
        self.path.write_bytes(self.header+self.modern+self.legacy)
        self.settings["account"]=c.digest("other");self.scan()
        self.assertEqual(self.counts(),{})
        self.settings.update(account=c.digest("acct"),since=self.t+100)
        self.scan()
        self.assertEqual(self.counts(),{})
    def test_archived_compressed_same_request(self):
        try:
            from compression import zstd
        except ImportError:
            import zstandard as zstd
        self.path.write_bytes(self.header+self.modern+self.legacy)
        self.scan()
        p=self.path.with_suffix(".jsonl.zst")
        p.write_bytes(zstd.compress(self.path.read_bytes()))
        self.scan(p)
        self.assertEqual(self.counts(),{"usage":1,"snapshots":1})
    def test_live_quota_verified_account_only(self):
        called = []
        def rpc(number,method,params):
            called.append(method)
            if method=="account/read":
                return {"account":{"type":"chatgpt"}, "workspaceRouting":{"chatgptAccountId":"shared"}}
            return {"accountId":"shared","rateLimitsByLimitId":{
                "codex":{"primary":{"windowDurationMins":10080,"usedPercent":24,"resetsAt":self.t+200}},
                "premium":{"primary":{"windowDurationMins":300,"usedPercent":3,"resetsAt":self.t+200}}}}
        self.assertEqual(c.live_data(rpc,c.digest("another"),lambda:self.t),[])
        self.assertEqual(called,["account/read"])
        self.assertEqual(c.live_data(rpc,c.digest("shared"),lambda:self.t),[
            {"ts":self.t,"window_minutes":10080,"used":24,"reset":self.t+200,"source":"live"}])

    def test_dashboard_handoff_uses_bound_origin_and_only_one_time_code(self):
        config = self.path.with_suffix(".json")
        settings = {"server":"https://example.test/local/", "credential":"device-secret"}
        config.write_text(json.dumps(settings),encoding="utf-8")
        reply = {"code":"opaque-12345", "url":"https://elsewhere.test/", "token":"never-use"}
        with patch.object(c, "SETTINGS", config), patch.object(c, "post", return_value=reply) as post, \
                patch.object(c, "launch_dashboard_url", return_value=True) as launch:
            c.open_dashboard()
        post.assert_called_once_with(settings, "api/device-login-code", {})
        launch.assert_called_once_with("https://example.test/local/#device-login=opaque-12345")

    def test_browser_open_failure_does_not_expose_handoff(self):
        config = self.path.with_suffix(".json")
        config.write_text(json.dumps({"server":"https://example.test/","credential":"secret"}),encoding="utf-8")
        with patch.object(c, "SETTINGS", config), patch.object(c, "post", return_value={"code":"opaque"}), \
                patch.object(c, "launch_dashboard_url", side_effect=RuntimeError("opaque")):
            with self.assertRaisesRegex(RuntimeError,"默认浏览器") as caught:
                c.open_dashboard()
            self.assertNotIn("opaque",str(caught.exception))

    def test_manual_login_code_is_shown_only_in_local_terminal(self):
        config=self.path.with_suffix(".json")
        settings={"server":"https://example.test/local/","credential":"private-device-token"}
        config.write_text(json.dumps(settings),encoding="utf-8")
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        output=Terminal()
        with patch.object(c, "SETTINGS", config), patch.object(c, "post", return_value={"code":"Y713-P8WF-5XNM"}) as post, \
                patch.object(c.sys, "stdout", output), patch.object(c, "launch_dashboard_url") as launch, \
                self.assertNoLogs(c.LOG,level="DEBUG"):
            c.show_device_login_code()
        post.assert_called_once_with(settings,"api/device-login-code",{"manual":True})
        self.assertIn("\nY713-P8WF-5XNM\n", output.getvalue())
        self.assertNotIn("private-device-token", output.getvalue())
        launch.assert_not_called()
        with patch.object(c.sys, "stdout", io.StringIO()), patch.object(c, "post") as redirected:
            with self.assertRaisesRegex(RuntimeError,"本机终端"):
                c.show_device_login_code()
        redirected.assert_not_called()

    def test_existing_member_adds_device_without_name_prompt_and_can_retry(self):
        config = c.DATA_DIR / "device.json"
        pending = c.DATA_DIR / "enrollment.pending"
        args = SimpleNamespace(server="https://example.test/local/", history_days=7,
                               codex_home=self.folder.name, include_unscoped=False)
        messages = []

        def server(settings, route, body):
            self.assertEqual(route, "api/enroll-device")
            self.assertNotIn("credential", settings)
            messages.append(body.copy())
            if len(messages) == 1:
                raise OSError("Lost HTTP response")
            return {"token": body["enrollment_secret"], "device_id": 9, "username": "演示成员"}

        with patch.object(c, "SETTINGS", config), patch.object(c, "post", side_effect=server), \
                patch.dict(os.environ, {"CODEX_USAGE_PAIR_CODE": "", "CODEX_USAGE_DEVICE_NAME": "电脑甲"}), \
                patch.object(c.getpass, "getpass", return_value="sample-pair-code") as prompt, \
                patch("builtins.input", side_effect=AssertionError("unexpected second prompt")):
            with self.assertRaises(OSError):
                c.setup(args)
            self.assertTrue(pending.exists())
            self.assertFalse(config.exists())
            c.setup(args)
            prompt.assert_called_once()
            with self.assertRaisesRegex(ValueError, "已经绑定"):
                c.setup(args)
        self.assertEqual(messages[0], messages[1])
        self.assertEqual(messages[0]["device_name"], "电脑甲")
        self.assertRegex(messages[0]["enrollment_secret"], r"^[A-Za-z0-9_-]{43}$")
        stored = json.loads(config.read_text("utf-8"))
        self.assertEqual(stored["device_id"], 9)
        self.assertEqual(c.read_protected(stored["credential"]), messages[0]["enrollment_secret"])
        self.assertFalse(pending.exists())

    def test_invitee_selects_name_and_retries_only_name_on_collision(self):
        config = c.DATA_DIR / "device.json"
        args = SimpleNamespace(server="https://example.test/", history_days=7,
                               codex_home=self.folder.name, include_unscoped=False)
        sent = []

        def serve(req, timeout):
            body = json.loads(req.data)
            sent.append(body)
            if "name" not in body or body["name"] == "占用":
                status, reason = (409, "name_taken") if "name" in body else (422, "name_required")
                message = io.BytesIO(json.dumps({"error_code":reason}).encode())
                raise c.error.HTTPError(req.full_url, status, "", {}, message)
            if len(sent) == 3:
                raise c.error.URLError("lost reply for committed enrollment")
            reply = {"token":body["enrollment_secret"], "device_id":8, "username":body["name"]}
            return io.BytesIO(json.dumps(reply).encode())

        with patch.object(c, "SETTINGS", config), patch.dict(os.environ, {"CODEX_USAGE_PAIR_CODE":""}), \
                patch.object(c.request, "build_opener") as network, patch.object(c.getpass, "getpass", return_value="invite") as code, \
                patch("builtins.input", side_effect=[" ", "占用", "  新昵称  "]) as name:
            network.return_value.open.side_effect = serve
            with self.assertRaises(c.error.URLError):
                c.setup(args)
            c.setup(args)
        code.assert_called_once()
        self.assertEqual(name.call_count, 3)
        self.assertEqual([body.get("name") for body in sent], [None, "占用", "新昵称", "新昵称"])
        self.assertEqual({body["code"] for body in sent}, {"invite"})
        self.assertEqual(len({body["enrollment_secret"] for body in sent}), 1)
        self.assertEqual(json.loads(config.read_text("utf-8"))["device_id"], 8)

    def test_invalid_invite_allows_new_code_on_next_attempt(self):
        args = SimpleNamespace(server="https://example.test/", history_days=7,
                               codex_home=self.folder.name, include_unscoped=False)
        with patch.object(c, "SETTINGS", c.DATA_DIR / "device.json"), \
                patch.dict(os.environ, {"CODEX_USAGE_PAIR_CODE": "mistyped"}), \
                patch.object(c, "post", side_effect=c.ServerError(403, "api/enroll-device")):
            with self.assertRaises(c.ServerError):
                c.setup(args)
        self.assertFalse((c.DATA_DIR / "enrollment.pending").exists())

    @unittest.skipUnless(os.name == "nt", "Windows desktop confirmation")
    def test_only_confirmed_matching_clipboard_request_can_approve(self):
        config = c.DATA_DIR / "device.json"
        settings = {"server":"https://example.test/local/", "credential":"local-secret"}
        config.write_text(json.dumps(settings), encoding="utf-8")
        item = {"type":"codex-usage-login", "server":settings["server"],
                "challenge":"A" * 43, "compare":"040517"}
        with patch.object(c, "SETTINGS", config), patch.object(c, "clipboard_text") as clipboard, \
                patch.object(c, "post", return_value={"ok":True}) as post, patch.object(c, "confirm_login") as confirm:
            for bad in ["", json.dumps(dict(item, server="https://elsewhere.test/")),
                        json.dumps(dict(item, compare=40517))]:
                clipboard.return_value = bad
                with self.assertRaises(ValueError):
                    c.approve_browser()
            confirm.assert_not_called()
            post.assert_not_called()
            clipboard.return_value = json.dumps(item)
            confirm.return_value = False
            c.approve_browser()
            self.assertIn("040517", confirm.call_args.args[0])
            post.assert_not_called()
            confirm.return_value = True
            c.approve_browser()
            post.assert_called_once_with(settings, "api/browser-approve",
                                        {"challenge":"A" * 43, "compare":"040517"})

    @unittest.skipUnless(os.name == "nt", "Windows HTTPS handler")
    def test_uses_registered_edge_with_single_url_argument(self):
        executable = c.DATA_DIR / "msedge.exe"
        executable.touch()
        def locate(flags, kind, scheme, verb, out, size):
            self.assertEqual((scheme,verb),("https","open"))
            out.value = str(executable)
            return 0

        with patch.object(c.ctypes.windll.shlwapi,"AssocQueryStringW",side_effect=locate), \
                patch.object(c.subprocess,"Popen") as popen, patch.object(c.webbrowser,"open_new_tab") as shell:
            url = "https://example.test/#device-login=synthetic"
            self.assertTrue(c.launch_dashboard_url(url))
            self.assertEqual(popen.call_args.args[0], [str(executable),url])
            shell.assert_not_called()
    def test_refuse_changed_or_unsigned_account(self):
        def rpc(number,method,params):
            if number==2:
                return {"account":{"type":"chatgpt"},"workspaceRouting":{"chatgptAccountId":"original"}}
            return {"accountId":"different","rateLimits":{"primary":{
                "windowDurationMins":300,"usedPercent":4,"resetsAt":self.t+600}}}
        self.assertEqual(c.live_data(rpc,c.digest("original"),lambda:self.t),[])
        self.assertEqual(c.live_data(lambda *args: {"account":None},c.digest("original"),lambda:self.t),[])
    @unittest.skipUnless(os.name=="nt","Windows DPAPI")
    def test_protection_roundtrip(self):
        test=b"synthetic";cipher=c.dpapi(test)
        self.assertNotIn(test,cipher)
        self.assertEqual(c.dpapi(cipher,decrypt=True),test)


if __name__ == "__main__":unittest.main()
