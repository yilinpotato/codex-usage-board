import json
import io
import os
import sqlite3
import ssl
import sys
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/client"))
import collector as c
native_mac_keychain = c.mac_keychain


def row(kind, time, payload):
    return json.dumps({"type":kind,"timestamp":time,"payload":payload}).encode()+b"\n"


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        saved_dir = c.DATA_DIR
        c.DATA_DIR = Path(self.folder.name)
        self.addCleanup(setattr,c,"DATA_DIR",saved_dir)
        if sys.platform == "darwin":
            self.mock_keychain()
        self.db = c.database(c.digest("acct"))
        self.addCleanup(self.db.close)
        self.path = c.DATA_DIR/"sample.jsonl"
        self.t = 1796700000
        self.header = row("session_meta",self.t,{"id":"one","creator_account_id":"acct","model_provider":"openai"})
        self.settings = {"since":self.t,"account":c.digest("acct")}
        self.n = {"input_tokens":100,"cached_input_tokens":70,"output_tokens":7,"total_tokens":107}
        self.limits = {"account_id":"acct","limit_id":"codex","primary":{"used_percent":5,"window_minutes":10080,"resets_at":self.t+1000}}
        self.modern = row("token_usage_record",self.t,{"account_id":"acct","response_id":"request-secret","thread_id":"one","usage": self.n})
        self.legacy = row("event_msg", self.t+2, {"type":"token_count","account_id":"acct","rate_limits":self.limits,"info":{"last_token_usage":dict(self.n,account_id="acct"),"total_token_usage":self.n}})

    def mock_keychain(self):
        values = {}
        def access(purpose, action, value=None):
            if action == "write":
                values[purpose] = value
            elif action == "read":
                return values[purpose]
            elif action == "delete":
                values.pop(purpose, None)
        fake = patch.object(c, "mac_keychain", side_effect=access)
        fake.start()
        self.addCleanup(fake.stop)
        return values
    def scan(self,p=None):
        with self.db:c.scan_file(self.db,p or self.path,self.settings)
    def counts(self):
        return dict(self.db.execute("select kind,count(*) from outbox group by kind"))
    def test_duplicates_and_payload_allowlist(self):
        self.path.write_bytes(self.header+self.legacy+self.modern+self.modern+self.legacy)
        self.scan();self.scan()
        self.assertEqual(self.counts(),{"usage":1,"snapshots":1})
        data,=self.db.execute("select data from outbox where kind='usage'").fetchone()
        self.assertEqual(set(json.loads(data)),{"account_tag","ts","id","input","output","cached"})
        self.assertNotIn("request-secret",data)

    def test_request_model_and_matched_turn_context(self):
        def req(key,turn,model=None):
            item={"account_id":"acct","response_id":key,"turn_id":turn,"usage":self.n}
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

    def test_legacy_queue_is_quarantined_and_retained_proven_rows_are_replayed(self):
        import contextlib
        oldpath = c.DATA_DIR / "queue.sqlite3"
        with contextlib.closing(sqlite3.connect(oldpath)) as old:
            old.executescript("""CREATE TABLE outbox(kind TEXT, id TEXT, data TEXT);
                CREATE TABLE checkpoints(path TEXT,offset INTEGER); PRAGMA user_version=1;
                INSERT INTO outbox VALUES('usage','unknown','{"input":222}');
                INSERT INTO checkpoints VALUES('legacy',55555);""")
        ctx=row("turn_context",self.t,{"turn_id":"turn","model":"gpt-6.2-sol"})
        self.path.write_bytes(self.header+ctx+self.modern+self.modern.replace(b"request-secret",b"another"))
        self.scan()
        self.assertEqual([x[0] for x in self.db.execute("SELECT id FROM outbox ORDER BY rowid")],
                         [c.digest("req:request-secret"), c.digest("req:another")])
        self.assertEqual(self.db.execute("SELECT DISTINCT json_extract(data,'$.model') FROM outbox").fetchall(),[("gpt-6.2-sol",)])
        self.db.execute("DELETE FROM outbox")
        self.db.commit()
        with contextlib.closing(c.database(c.digest("acct"))) as upgraded:
            c.scan_file(upgraded,self.path,self.settings)
            self.assertEqual(upgraded.execute("SELECT count(*) FROM outbox").fetchone()[0],0)
        with contextlib.closing(sqlite3.connect(oldpath)) as old:
            self.assertEqual(old.execute("SELECT id FROM outbox").fetchall(), [("unknown",)])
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

    def test_same_session_switches_accounts_and_missing_provenance_is_skipped(self):
        def req(name, **fields):
            return row("token_usage_record", self.t, {"response_id":name, "thread_id":"one",
                       "usage":self.n, **fields})
        self.settings["include_unscoped"] = True  # old setting cannot relax the scope
        self.path.write_bytes(self.header + req("foreign",account_id="other") + req("unknown")
                              + req("conflict",chatgpt_account_id="acct",account_id="other")
                              + req("api-key",account_id="acct",auth_mode="apikey")
                              + req("target",account_id="acct"))
        self.scan()
        self.assertEqual(self.db.execute("SELECT id FROM outbox").fetchall(), [(c.digest("req:target"),)])
        foreign_header = row("session_meta",self.t,{"id":"one","creator_account_id":"other","model_provider":"openai"})
        second = c.DATA_DIR/"resumed.jsonl"
        second.write_bytes(foreign_header + req("still-target",account_id="acct") + req("still-unknown"))
        self.scan(second)
        self.assertEqual({x[0] for x in self.db.execute("SELECT id FROM outbox")},
                         {c.digest("req:target"), c.digest("req:still-target")})

    def test_admin_only_explicitly_confirmed_live_workspace_can_pin(self):
        url = {"home":str(c.DATA_DIR)}
        tag = c.digest("designated")
        with patch.object(c, "post", return_value={"account_tag":None,"can_initialize":False}) as post, \
                patch.object(c, "local_identity") as identity, patch("builtins.input") as confirm:
            self.assertIsNone(c.shared_scope(url))
            identity.assert_not_called()
            confirm.assert_not_called()
            post.assert_called_once_with(url, "api/account-scope", None)
        with patch.object(c, "post") as post, patch.object(c, "local_identity") as identity, \
                patch.object(c.sys, "stdin") as stdin, patch.object(c.sys, "stdout") as stdout, \
                patch("builtins.input", return_value="确认"):
            stdin.isatty.return_value = stdout.isatty.return_value = True
            post.return_value = {"account_tag":None,"can_initialize":True}
            identity.side_effect = [("designated","demo@example.test"), ("switched",None)]
            with self.assertRaisesRegex(RuntimeError, "切换"):
                c.shared_scope(url)
            post.assert_called_once()
            post.reset_mock()
            identity.side_effect = [("designated",None),("designated",None)]
            post.side_effect = [{"account_tag":None,"can_initialize":True},{"account_tag":tag,"can_initialize":False}]
            self.assertEqual(c.shared_scope(url),tag)
            self.assertEqual(post.call_args.args,(url,"api/account-scope",{"account_tag":tag}))

    def estimate_pair(self, name="private-response", delay=1, req=None, event=None, counts=None, limits=None):
        request = dict(response_id=name, thread_id="one", turn_id="turn", usage=self.n, model="gpt-6.3-astra")
        request.update(req or {})
        rate = dict(limit_id="codex",primary=dict(self.limits["primary"]))
        rate.update(limits or {})
        reply = dict(type="token_count", info={"last_token_usage":counts or self.n}, rate_limits=rate)
        reply.update(event or {})
        return row("token_usage_record",self.t,request), row("event_msg",self.t+delay,reply)

    def test_replay_v2_and_wait_for_an_independently_verified_reset(self):
        req, event = self.estimate_pair()
        self.path.write_bytes(self.header + req + row("response_item",self.t,{"unrelated":True}) + event)
        stat = self.path.stat()
        with self.db:
            self.db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?)",
                (str(self.path),stat.st_size,stat.st_mtime_ns,stat.st_size,'{"modern":true,"last_total":0}'))
        self.scan()
        self.assertEqual(self.counts(),{})
        self.settings["quota_anchors"] = {(10080,self.t+1001)}
        self.scan()
        self.assertEqual(self.counts(),{})
        # A second verified sample with one second of jitter must not invalidate the exact match.
        self.settings["quota_anchors"] = {(10080,self.t+1000), (10080,self.t+1001)}
        self.scan()
        data, = self.db.execute("SELECT data FROM outbox").fetchone()
        self.assertEqual(json.loads(data),dict(account_tag=self.settings["account"],
            id=c.digest("req:private-response"),ts=self.t,input=100,cached=70,output=7,
            model="gpt-6.3-astra",estimate=[10080,self.t+1000]))
        self.db.execute("DELETE FROM outbox")
        self.scan()
        self.assertEqual(self.counts(),{})

    def test_only_adjacent_unambiguous_shared_requests_are_estimated(self):
        self.settings["quota_anchors"] = {(10080,self.t+1000)}
        a,b = self.estimate_pair()
        invalid = [self.header.replace(b"acct",b"else")+a+b, self.header.replace(b"openai",b"other")+a+b,
                   self.header+a+row("event_msg",self.t,{"type":"task_started","turn_id":"next"})+b,
                   self.header+a+row("turn_context", self.t,{"turn_id":"next"})+b,
                   self.header+a+row("event_msg",self.t,{"type":"token_count"})+b]
        for case in (dict(req={"account_id":"other"}), dict(req={"thread_id":"parent"}),
                     dict(req={"usage":dict(self.n,auth_mode="apikey")}),dict(req={"provider":"gateway"}),
                     dict(counts=dict(self.n,cached_input_tokens=69)),dict(counts=dict(self.n,output_tokens=6)),
                     dict(counts=dict(self.n,input_tokens=99)),dict(event={"turn_id":"different"}),
                     dict(event={"response_id":"unrelated"}),dict(event={"account_id":"other"}),
                     dict(event={"model_provider":"other"}),dict(counts=dict(self.n,account_id="other")),
                     dict(limits={"account_id":"other"}), dict(limits={"limit_id":"spark"}),
                     dict(limits={"primary":dict(self.limits["primary"],resets_at=self.t+999)}),
                     dict(limits={"secondary":{"window_minutes":300,"resets_at":self.t+800}}),
                     dict(delay=16), dict(delay=-1)):
            invalid.append(self.header+b"".join(self.estimate_pair(**case)))
        for i, payload in enumerate(invalid):
            path = c.DATA_DIR/f"invalid{i}.jsonl"
            path.write_bytes(payload)
            self.scan(path)
            self.assertEqual(self.counts(),{},f"case {i}")
        self.settings["quota_anchors"].add((10080,self.t+2000))
        self.path.write_bytes(self.header+a+b)
        self.scan()
        self.assertEqual(self.counts(),{})  # superseded reset

    def test_incremental_split_duplicate_and_direct_evidence_take_precedence(self):
        self.settings["quota_anchors"] = {(10080,self.t+1000)}
        a,b = self.estimate_pair()
        self.path.write_bytes(self.header+a+b[:-2])
        self.scan()
        self.assertEqual(self.counts(),{})
        with self.path.open("ab") as f:
            f.write(b[-2:]+b)
        self.scan()
        self.assertEqual(self.counts(),{"usage":1})
        self.assertIn("estimate",self.db.execute("SELECT data FROM outbox").fetchone()[0])
        direct,_ = self.estimate_pair(req={"account_id":"acct"})
        with self.path.open("ab") as f:
            f.write(direct+a+b)
        self.scan()
        self.assertEqual(self.counts(),{"usage":1})
        self.assertNotIn("estimate",self.db.execute("SELECT data FROM outbox").fetchone()[0])

    def test_new_window_is_committed_and_checked_before_first_estimate(self):
        config = dict(home=str(c.DATA_DIR),since=self.t)
        tag = self.settings["account"]
        snap = dict(ts=self.t,window_minutes=10080,reset=self.t+1000,source="live",used=8,account_tag=tag)
        self.path.write_bytes(self.header+b"".join(self.estimate_pair()))
        actions = []
        def board(settings,route,payload):
            actions.append((route,payload))
            if route == "api/account-scope":
                return {"account_tag":tag,"quota_anchors":[[10080,self.t+1000]] if len(actions)>1 else []}
            return {"ok":True}
        with patch.object(c,"bound_device",return_value=(dict(config,credential=c.KEYCHAIN_MARKER),None)), \
                patch.object(c,"post",side_effect=board),patch.object(c,"files",return_value=[self.path]), \
                patch.object(c,"fetch_live",return_value=("shared",[snap])):
            c.run_sync()
        self.assertEqual([a[0] for a in actions],["api/account-scope","api/sync"]*2)
        self.assertEqual(actions[1][1]["usage"],[])
        self.assertEqual(actions[1][1]["snapshots"],[snap])
        self.assertEqual(actions[3][1]["usage"][0]["estimate"],[10080,self.t+1000])
        self.assertEqual(self.counts(),{})

    def test_v2_batch_ignores_old_binding_and_foreign_or_untagged_rows(self):
        url = "https://example.test/"
        config = c.DATA_DIR/"device.json"
        config.write_text(json.dumps({"server":url, "account":c.digest("old"), "include_unscoped":True,
                                      "credential":c.base64.b64encode(b"unused").decode(), "home":str(c.DATA_DIR), "since":0}))
        proven = dict(id="proof",ts=self.t,input=5,cached=2,output=4,account_tag=c.digest("acct"))
        with self.db:
            for name, val in (("allowed", proven), ("foreign",dict(proven,account_tag=c.digest("other"))),
                              ("unknown",{"id":"missing"})):
                c.queue(self.db,"usage",name,val)
        requests = []
        def sink(settings, route, payload):
            requests.append((route,payload))
            return {"account_tag":c.digest("acct")} if route=="api/account-scope" else {"ok":True}
        with patch.object(c, "SETTINGS", config), patch.object(c, "post", side_effect=sink), \
                patch.object(c, "fetch_live", return_value=("other", [])):
            c.run_sync()
        self.assertEqual(requests,[("api/account-scope",None), ("api/sync", {
            "account_tag":c.digest("acct"),"scope_version":2,"collector_version":c.COLLECTOR_VERSION,
            "account_status":"other","usage":[proven],"snapshots":[]})])
        self.assertEqual({x[0] for x in self.db.execute("SELECT id FROM outbox")}, {"foreign","unknown"})

    def test_one_retry_for_sync_and_scope_read_preserves_payload(self):
        settings = {"server":"https://example.test/"}
        for route, body in (("api/sync", {"usage":[{"id":"same"}]}), ("api/account-scope", None)):
            with self.subTest(route=route), patch.object(c.request, "build_opener") as network, \
                    patch.object(c.time, "sleep") as sleep:
                send = network.return_value.open
                send.side_effect = [c.error.URLError(ssl.SSLEOFError()), io.BytesIO(b'{"ok":true}')]
                self.assertEqual(c.post(settings, route, body), {"ok":True})
                first, retry = send.call_args_list
                self.assertEqual(first.args[0].data, retry.args[0].data)
                self.assertEqual(first.args[0].full_url, retry.args[0].full_url)
                self.assertLessEqual(retry.kwargs["timeout"], 15)
                sleep.assert_called_once()
                send.reset_mock()
                send.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    c.post(settings, route, body)
                self.assertEqual(send.call_count, 2)

    def test_no_replay_for_writes_or_failed_validation(self):
        settings = {"server":"https://example.test/"}
        for route in ("api/device-login-code", "api/enroll-device", "api/browser-approve", "api/account-scope"):
            with self.subTest(route=route), patch.object(c.request, "build_opener") as network:
                network.return_value.open.side_effect = c.error.URLError(ssl.SSLEOFError())
                with self.assertRaises(c.error.URLError):
                    c.post(settings, route, {})
                network.return_value.open.assert_called_once()
        for exc, kind in ((c.error.URLError(ssl.SSLCertVerificationError()), c.error.URLError),
                          (c.error.HTTPError("https://example.test/",409,"",{},io.BytesIO()), RuntimeError)):
            with self.subTest(error=kind), patch.object(c.request, "build_opener") as network:
                network.return_value.open.side_effect = exc
                with self.assertRaises(kind):
                    c.post(settings, "api/sync", {})
                network.return_value.open.assert_called_once()

    def test_sync_conflicts_report_specific_recovery_without_echoing_server_output(self):
        for code, label in [('scope_conflict','工作区'),('client_outdated','采集器版本过旧'),
                            ('anchor_missing','额度快照'),('scope_missing','管理员'),
                            ('row_conflict','来源'),('unknown','版本')]:
            data=json.dumps({'error_code':code,'error':'do not print untrusted details'}).encode()
            err=c.error.HTTPError('https://example.test/',409,'',{},io.BytesIO(data))
            with self.subTest(code=code),patch.object(c,'request_json',side_effect=err):
                with self.assertRaisesRegex(RuntimeError,label) as failure:
                    c.post({'server':'https://example.test/'},'api/sync',{})
                self.assertNotIn('untrusted',str(failure.exception))

    def test_probe_timeout_rechecks_identity_before_retrying_quota(self):
        settings = dict(self.settings, home=str(c.DATA_DIR))
        account = {"account":{"type":"chatgpt"}, "workspaceRouting":{"chatgptAccountId":"acct"}}
        config = {"config":{"model_provider":"openai"}}
        for retry_reply, expected in (({"account":None}, "signed_out"),
                                      ({"account":{"type":"apiKey"}}, "other"),
                                      (c.queue_module.Empty(), "unavailable")):
            first = Mock(side_effect=[account, config, c.queue_module.Empty()])
            retry = Mock(side_effect=[retry_reply])
            with self.subTest(status=expected), patch.object(c, "codex_executable", return_value="codex"), \
                    patch.object(c, "app_server", side_effect=[nullcontext(first), nullcontext(retry)]) as start, \
                    patch.object(c.time, "sleep"):
                self.assertEqual(c.fetch_live(settings), (expected, []))
                self.assertEqual(start.call_count, 2)
                retry.assert_called_once_with(2, "account/read", {"refreshToken":False})

    def test_identity_timeout_retries_once_and_recovers_verified_quota(self):
        settings = dict(self.settings, home=str(c.DATA_DIR))
        reply = {"accountId":"acct","rateLimits":{"limitId":"codex","primary":{
            "windowDurationMins":300,"usedPercent":4,"resetsAt":self.t+600}}}
        retry = Mock(side_effect=[{"account":{"type":"chatgpt"}, "workspaceRouting":{"chatgptAccountId":"acct"}},
                                  {"config":{"model_provider":"openai"}}, reply])
        with patch.object(c, "codex_executable", return_value="codex"), patch.object(c.time, "sleep"), \
                patch.object(c.time, "time", return_value=self.t), patch.object(c, "app_server") as start:
            start.side_effect = [c.subprocess.TimeoutExpired("codex", 15), nullcontext(retry)]
            status, rows = c.fetch_live(settings)
        self.assertEqual(start.call_count, 2)
        self.assertEqual(status, "shared")
        self.assertEqual(rows[0]["used"], 4)

    def test_legacy_usage_and_snapshot_must_prove_their_own_account(self):
        unscoped = dict(self.limits)
        unscoped.pop("account_id")
        base = {"type":"token_count","info":{"last_token_usage":self.n,"total_token_usage":self.n}}
        proven_info = dict(base["info"],last_token_usage=dict(self.n,account_id="acct"))
        self.path.write_bytes(self.header + row("event_msg",self.t,dict(base,rate_limits=unscoped))
                              + row("event_msg",self.t+1,dict(base,account_id="other",rate_limits=self.limits))
                              + row("event_msg",self.t+2,dict(base,account_id="acct",rate_limits=unscoped))
                              + row("event_msg",self.t+3,dict(base,account_id="acct",info=proven_info,rate_limits=unscoped)))
        self.scan()
        self.assertEqual(self.counts(),{"usage":1})
        self.assertEqual(json.loads(self.db.execute("SELECT data FROM outbox").fetchone()[0])["ts"], self.t+3)

    def test_first_party_request_rejects_conflicting_and_unknown_providers(self):
        def totals(header, event, *, turn=None):
            event = {"response_id":"request", "account_id":"acct", "usage":self.n, **event}
            context = row("turn_context",self.t,{"turn_id":"x", **turn}) if turn else b""
            self.path.write_bytes(row("session_meta",self.t,{"id":"one", **header})+context+
                                  row("token_usage_record",self.t,dict(event,turn_id="x")))
            self.db.execute("DELETE FROM checkpoints")
            self.db.execute("DELETE FROM outbox")
            self.scan()
            return self.counts()
        self.assertEqual(totals({}, {}),{})
        self.assertEqual(totals({"model_provider":"custom"},{"provider":"openai"},turn={"provider":"openai"}),{})
        self.assertEqual(totals({"model_provider":"openai"},{},turn={"provider":"custom"}),{})
        self.assertEqual(totals({"model_provider":"openai"},{"usage":dict(self.n,providerId="private")}),{})
        self.assertEqual(totals({"model_provider":"openai"},{"usage":dict(self.n,accountId="other")}),{})
        self.assertEqual(totals({"model_provider":"openai"},{"authMode":"apiKey"}),{})
        self.assertEqual(totals({},{"provider":"openai"}),{"usage":1})

    def test_status_for_signed_out_other_unavailable_and_shared(self):
        cases = [
            ({"account":None}, "signed_out"),
            ({}, "unavailable"),
            ({"account":{"type":"chatgpt"}}, "unavailable"),
            ({"account":{"type":"apiKey"}}, "other"),
            ({"account":{"type":"chatgpt"}, "workspaceRouting":{"chatgptAccountId":"different"}}, "other"),
        ]
        for response, status in cases:
            def rpc(number,method,params):
                self.assertEqual(method,"account/read")
                return response
            with self.subTest(status=status):
                self.assertEqual(c.live_data(rpc,c.digest("acct"),lambda:self.t),(status,[]))
        reply={"account":{"type":"chatgpt","email":"example@personal.test"},
               "workspaceRouting":{"chatgptAccountId":"acct"}}
        kind, identity, mask=c.read_identity(lambda *args:reply)
        self.assertEqual(mask,"e***@p***")
        self.assertEqual(c.identity_status(kind,identity,None),"unavailable")
        self.assertEqual(c.identity_status(kind,identity,c.digest("acct")),"shared")

    def test_live_quota_missing_account_and_gateway_and_switch_are_skipped(self):
        account = {"account":{"type":"chatgpt"}, "workspaceRouting":{"chatgptAccountId":"acct"}}
        limit = {"rateLimits":{"limitId":"codex","primary":{
            "windowDurationMins":300,"usedPercent":4,"resetsAt":self.t+600}}}
        for provider, snapshot in ((None, limit), (None, dict(limit,accountId="other")),
                                   ("third-party",dict(limit,accountId="acct"))):
            answers = {"account/read":account,"config/read":{"config":{"model_provider":provider}},
                       "account/rateLimits/read":snapshot}
            self.assertEqual(c.live_data(lambda n,m,p: answers[m],c.digest("acct"),lambda:self.t),("shared",[]))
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
            if method=="config/read":
                return {"config":{"model_provider":None}}
            return {"accountId":"shared","rateLimitsByLimitId":{
                "codex":{"primary":{"windowDurationMins":10080,"usedPercent":24,"resetsAt":self.t+200}},
                "premium":{"primary":{"windowDurationMins":300,"usedPercent":3,"resetsAt":self.t+200}}}}
        self.assertEqual(c.live_data(rpc,c.digest("another"),lambda:self.t),("other", []))
        self.assertEqual(called,["account/read"])
        self.assertEqual(c.live_data(rpc,c.digest("shared"),lambda:self.t),("shared", [
            {"account_tag":c.digest("shared"),"ts":self.t,"window_minutes":10080,"used":24,"reset":self.t+200,"source":"live"}]))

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
        self.assertEqual(c.read_protected(stored["credential"], server=stored["server"]), messages[0]["enrollment_secret"])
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

    def test_mac_pending_enrollment_origin_and_cleanup(self):
        config, pending = c.DATA_DIR / "device.json", c.DATA_DIR / "enrollment.pending"
        url = "https://example.test/local/"
        args = SimpleNamespace(server=url, history_days=7, codex_home=self.folder.name, include_unscoped=False)
        vault = self.mock_keychain()
        replies = []
        def serve(settings, route, body):
            replies.append(body.copy())
            if len(replies) == 1:
                raise OSError("connection lost")
            return {"token":body["enrollment_secret"], "username":"演示", "device_id":1}
        with patch.object(c, "SETTINGS", config), patch.object(c.sys, "platform", "darwin"), \
                patch.dict(os.environ, {"CODEX_USAGE_PAIR_CODE":"synthetic-code"}), patch.object(c, "post", side_effect=serve):
            with self.assertRaises(OSError):
                c.setup(args)
            self.assertEqual(json.loads(pending.read_text()), c.KEYCHAIN_MARKER)
            self.assertIn("synthetic-code", vault["pending"])
            c.setup(args)
            self.assertEqual(replies[0], replies[1])
            saved = json.loads(config.read_text())
            self.assertEqual(saved["credential"], c.KEYCHAIN_MARKER)
            self.assertEqual(set(vault), {"credential"})
            with self.assertRaisesRegex(RuntimeError, "地址"):
                c.read_protected(saved["credential"], server="https://different.test/")
            self.assertEqual(c.read_protected(saved["credential"], server=url), replies[0]["enrollment_secret"])
            c.forget_local()
            self.assertFalse(config.exists())
            self.assertFalse(vault)

    def test_mac_legacy_token_migrated_before_sync_and_saved_on_keychain_failure(self):
        config, url = c.DATA_DIR / "device.json", "https://example.test/"
        original = {"server":url, "home":str(c.DATA_DIR), "since":self.t,
                    "credential":c.base64.b64encode(b"historical-test-token").decode(), "device_id":7}
        config.write_text(json.dumps(original))
        self.mock_keychain()
        with patch.object(c, "SETTINGS", config), patch.object(c.sys, "platform", "darwin"), \
                patch.object(c, "post", return_value={"ok":True,"account_tag":c.digest("acct")}) as post, \
                patch.object(c, "fetch_live", return_value=("unavailable", [])):
            with patch.object(c, "mac_keychain", side_effect=RuntimeError("keychain locked")):
                with self.assertRaisesRegex(RuntimeError, "locked"):
                    c.run_sync()
            self.assertEqual(json.loads(config.read_text()), original)
            post.assert_not_called()
            c.run_sync()
            saved = json.loads(config.read_text())
            self.assertEqual(saved["device_id"], 7)
            self.assertEqual(saved["credential"], c.KEYCHAIN_MARKER)
            self.assertEqual(c.read_protected(saved["credential"], server=url), "historical-test-token")

    def test_mac_open_and_confirmation_keep_tickets_out_of_process_arguments(self):
        url = "https://example.test/local/#device-login=test-one-use-ticket"
        with patch.object(c.sys, "platform", "darwin"), patch.object(c.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout="true\n")
            self.assertTrue(c.launch_dashboard_url(url))
            run.return_value = SimpleNamespace(returncode=0, stdout="false\n")
            self.assertFalse(c.confirm_login("匹配 012345"))
        for action in run.call_args_list:
            self.assertEqual(action.args[0], ["/usr/bin/osascript", "-l", "JavaScript", "-"])
        self.assertIn(url, run.call_args_list[0].kwargs["input"])
        self.assertIn("012345", run.call_args_list[1].kwargs["input"])

    def test_mac_approval_ignores_wrong_origin_and_cancel(self):
        config = c.DATA_DIR / "device.json"
        settings = {"server":"https://example.test/local/", "credential":c.KEYCHAIN_MARKER}
        config.write_text(json.dumps(settings))
        payload = {"type":"codex-usage-login", "server":settings["server"],
                   "challenge":"a"*43, "compare":"005133"}
        with patch.object(c, "SETTINGS", config), patch.object(c.sys, "platform", "darwin"), \
                patch.object(c, "clipboard_text") as clip, patch.object(c, "confirm_login") as confirm, \
                patch.object(c, "post", return_value={"ok":True}) as post:
            clip.return_value = json.dumps(dict(payload, server="https://elsewhere.test/"))
            with self.assertRaises(ValueError):
                c.approve_browser()
            confirm.assert_not_called()
            clip.return_value = json.dumps(payload)
            confirm.return_value = False
            c.approve_browser()
            post.assert_not_called()
            confirm.return_value = True
            c.approve_browser()
            self.assertIn("005133", confirm.call_args.args[0])
            post.assert_called_once_with(settings, "api/browser-approve", {"challenge":"a"*43, "compare":"005133"})

    def test_mac_clipboard_reader_is_read_only_and_rejects_large_content(self):
        with patch.object(c.sys, "platform", "darwin"), patch.object(c.subprocess, "Popen") as launch:
            process = launch.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = io.BytesIO("看板".encode())
            self.assertEqual(c.clipboard_text(), "看板")
            self.assertEqual(launch.call_args.args[0], ["/usr/bin/pbpaste", "-Prefer", "txt"])
            process.stdout = io.BytesIO(b"x" * 16400)
            self.assertEqual(c.clipboard_text(), "")
            process.kill.assert_called_once()

    @unittest.skipUnless(sys.platform == "darwin" and os.getenv("CODEX_TEST_MAC_KEYCHAIN") == "1",
                         "optional macOS integration with temporary Keychain items")
    def test_mac_native_keychain_roundtrip(self):
        # The temporary profile path gives this test its own account identifier.
        try:
            native_mac_keychain("credential", "write", "synthetic")
            self.assertEqual(native_mac_keychain("credential", "read"), "synthetic")
            native_mac_keychain("credential", "write", "replacement")
            self.assertEqual(native_mac_keychain("credential", "read"), "replacement")
        finally:
            native_mac_keychain("credential", "delete")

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
        self.assertEqual(c.live_data(rpc,c.digest("original"),lambda:self.t),("shared", []))
        self.assertEqual(c.live_data(lambda *args: {"account":None},c.digest("original"),lambda:self.t),("signed_out", []))
    @unittest.skipUnless(os.name=="nt","Windows DPAPI")
    def test_protection_roundtrip(self):
        test=b"synthetic";cipher=c.dpapi(test)
        self.assertNotIn(test,cipher)
        self.assertEqual(c.dpapi(cipher,decrypt=True),test)


if __name__ == "__main__":unittest.main()
