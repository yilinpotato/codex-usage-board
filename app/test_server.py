import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import server
from attribution import model_weights

class UsageServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, TOKEN_DB=os.path.join(self.tmp.name,'stats.db'),
                              TOKEN_COOKIE_PATH='/',TOKEN_COOKIE_SECURE='0')
        self.env.start()
        self.t = 1795000000
        self.clock = patch.object(server,'now',lambda:self.t)
        self.clock.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.clock.stop)
        with server.app.app_context():
            server.initialize()
            with server.db():
                uid = server.db().execute("INSERT INTO users(name,password,admin) VALUES ('admin','',1)").lastrowid
                recovery,_=server.mint_login_code(uid)
        self.admin=server.app.test_client()
        self.user=server.app.test_client()
        self.assertEqual(self.admin.post('/api/device-login',json={'code':recovery}).status_code,200)
        code=self.admin.post('/api/invites',json={}).json['code']
        details={'name':'guest','code':code}
        self.guestid=self.user.post('/api/register',json=details).json['user']['id']
        self.assertEqual(server.app.test_client().post('/api/register',json=details).status_code,400)
        # Use device-backed sessions for the tests that advance the clock.
        for client in (self.admin,self.user):
            device=self.device(client,'test-login')
            response=client.post('/api/device-login-code',json={},
                                 headers={'Authorization':'Bearer '+device['token']})
            self.assertEqual(client.post('/api/device-login',json={'code':response.json['code']}).status_code,200)
            if client is self.admin:
                self.admin_device=device
        self.tag='a'*64
        self.assertEqual(self.admin.post('/api/account-scope',json={'account_tag':self.tag},
                         headers={'Authorization':'Bearer '+self.admin_device['token']}).status_code,200)

    def device(self,client,name):
        code=client.post('/api/pair-codes',json={}).json['code']
        info=client.post('/api/pair',json={'code':code,'name':name}).json
        self.assertEqual(client.post('/api/pair',json={'code':code,'name':name}).status_code,400)
        return info

    def sync(self,dev,usage=(),snapshots=(),**extra):
        return self.admin.post('/api/sync',headers={'Authorization':'Bearer '+dev['token']},
                               json={'account_tag':self.tag,'scope_version':2,
                                     'usage':[dict(row,account_tag=self.tag) for row in usage],
                                     'snapshots':[dict(row,account_tag=self.tag) for row in snapshots],**extra})

    def use(self,rid,ts,tokens):
        return {'id':rid,'ts':ts,'input':tokens-1,'cached':2,'output':1}

    def test_legacy_payload_mentions_upgrade_and_preserves_binding(self):
        device=self.admin_device
        headers={'Authorization':'Bearer '+device['token'],'User-Agent':'CodexUsageSync/1'}
        def legacy():
            return self.admin.post('/api/sync',headers=headers,json={'usage':[self.use('old',self.t,19)]})
        def details():
            return next(d for m in self.admin.get('/api/dashboard').json['members']
                        for d in m['devices'] if d['id']==device['device_id'])
        failed=legacy()
        self.assertEqual(failed.status_code,409)
        self.assertEqual(failed.json['error_code'],'client_outdated')
        self.assertEqual(details()['collector_version'],1)
        self.assertIsNone(details()['last_sync'])
        self.assertEqual(details()['periods']['all'],0)
        self.assertEqual(self.sync(device,[self.use('new',self.t,12)],collector_version=4).status_code,200)
        self.assertEqual(legacy().status_code,409)
        self.assertEqual(details()['collector_version'],4)
        self.assertEqual(details()['periods']['all'],12)

    def test_thirty_day_history_and_archive_boundary(self):
        day=86400
        cutoff=(self.t+28800)//day*day-28800-29*day
        with server.app.app_context(),server.db() as conn:
            conn.executemany("INSERT INTO scoped_snapshots VALUES(?,10080,10,?,'live',?)",
                [(t,t+day,self.tag) for t in [cutoff-1]+list(range(cutoff,self.t,900))])
        url='/api/dashboard?interval=15&days=30'
        page=self.admin.get(url).json
        self.assertEqual(page['history_older'],cutoff)
        self.assertEqual(len(page['history']),len(range(cutoff,self.t,900)))
        self.assertEqual(page['history'][-1]['ts'],cutoff)
        older=self.admin.get(url+'&before='+str(cutoff)).json
        self.assertIsNone(older['history_older'])
        self.assertEqual([r['ts'] for r in older['history']],[cutoff-1])

    def test_half_hour_balances_and_nonoverlapping_pies(self):
        start=self.t//1800*1800-7200
        end=self.t+900
        samples=[dict(self.snap(start+offset,end,used),source='live') for offset,used in
                 [(0,10),(600,12),(1800,12),(5400,16)]]
        usage=[self.use(str(i),start+i,tokens) for i,tokens in
               [(0,4),(1799,6),(1800,12),(3600,80),(5400,14)]]
        self.assertEqual(self.sync(self.admin_device,usage,samples).status_code,200)
        points=self.admin.get('/api/dashboard?interval=30').json['history'][::-1]
        self.assertEqual([p['slot']-start for p in points],[0,1800,5400])
        self.assertEqual([p['used'] for p in points],[12,12,16])
        self.assertEqual([p['shares'][0]['tokens'] for p in points],[10,12,14])
        self.assertTrue(points[0]['varied'])
        fine=self.admin.get('/api/dashboard?interval=15').json['history'][::-1]
        self.assertEqual([p['slot']-start for p in fine],[0,1800,5400])
        self.assertEqual([p['weight_total'] for p in fine],[4,12,14])

    def test_history_members_weighted_within_each_change_across_devices(self):
        a=self.admin_device
        b=self.device(self.user,'first')
        c=self.device(self.user,'second')
        t=self.t
        end=t+900
        samples=[dict(self.snap(t-offset,end,used),source='live') for offset,used in
                 [(200,1),(180,1),(100,6),(50,9),(10,10)]]
        self.assertEqual(self.sync(a,[self.use('first',t-200,40),
                         dict(self.use('a',t-100,50),model='high'),self.use('after',t,60)],samples).status_code,200)
        self.assertEqual(self.sync(b,[self.use('b',t-181,30),self.use('b2',t-99,10)]).status_code,200)
        self.assertEqual(self.sync(c,[dict(self.use('c',t-121,20),estimate=[300,end])]).status_code,200)
        with patch('attribution.model_weights',return_value={'high':2}):
            history=self.user.get('/api/dashboard').json['history']
        self.assertEqual(len(history),4)
        empty,single,multi,initial=history
        self.assertEqual(empty['shares'],[])
        self.assertEqual(single['shares'],[dict(id=self.guestid,name='guest',tokens=10,share=1)])
        self.assertEqual(multi['share_start'],t-200)
        self.assertEqual(multi['estimated_tokens'],20)
        self.assertEqual([m['tokens'] for m in multi['shares']],[50,50])
        self.assertEqual([m['name'] for m in multi['shares']],['admin','guest'])
        self.assertAlmostEqual(multi['shares'][0]['share'],2/3)
        self.assertAlmostEqual(multi['shares'][1]['share'],1/3)
        self.assertEqual(initial['shares'][0]['tokens'],40)

    def test_history_rollover_and_first_visible_interval(self):
        t=self.t
        samples=[self.snap(t-300,t-201,80)]
        samples.extend(self.snap(t-201+i,t-201+300*60,i%90) for i in range(202))
        self.assertEqual(self.sync(self.admin_device,[self.use(str(i),t-201+i,12)
                                 for i in (-1,0,1,2,201)],samples).status_code,200)
        history=self.admin.get('/api/dashboard').json['history']
        self.assertEqual(len(history),200)
        self.assertEqual(history[-1]['share_start'],t-200)
        self.assertEqual(history[-1]['shares'][0]['tokens'],12)
        self.assertEqual(history[0]['shares'][0]['tokens'],12)

    def test_history_uses_reset_second_at_start_of_new_cycle(self):
        t=self.t
        samples=[self.snap(t-90,t-60,90),self.snap(t-25,t-60+18000,4),self.snap(t,t-59+18000,5)]
        self.assertEqual(self.sync(self.admin_device,[self.use(str(i),t-i,12) for i in (61,60,26,25,0)],samples).status_code,200)
        last,after,before=self.admin.get('/api/dashboard').json['history']
        self.assertEqual(last['shares'][0]['tokens'],12)
        self.assertEqual(after['share_start'],t-60)
        self.assertEqual(after['shares'][0]['tokens'],36)
        self.assertEqual(before['shares'],[])

    def test_account_heartbeat_preserves_privacy_and_validates_before_writing(self):
        device=self.admin_device['device_id']
        headers={'Authorization':'Bearer '+self.admin_device['token']}
        def details(client):
            return next(d for m in client.get('/api/dashboard').json['members'] for d in m['devices'] if d['id']==device)
        for status in ('shared','other','signed_out','unavailable'):
            body={'account_tag':self.tag,'account_status':status,'usage':[],'snapshots':[]}
            self.assertEqual(self.admin.post('/api/sync',json=body,headers=headers).status_code,200)
            self.assertEqual((details(self.admin)['account_status'],details(self.admin)['account_checked_at']),(status,self.t))
        self.assertNotIn('account_status',details(self.user))
        for body in ({'account_status':'an email'}, {'account_status':'shared'}, {'account_tag':'b'*64,'account_status':'other'}):
            self.assertGreaterEqual(self.admin.post('/api/sync',json=body,headers=headers).status_code,400)
        self.assertEqual(details(self.admin)['account_status'],'unavailable')

    def snap(self,ts,reset,used):
        return {'ts':ts,'window_minutes':300,'reset':reset,'used':used}

    def test_live_anchors_are_private_distinct_and_bounded(self):
        guest=self.device(self.user,'new')
        def scope():
            return self.user.get('/api/account-scope',headers={'Authorization':'Bearer '+guest['token']}).json
        self.assertNotIn('quota_anchors',scope())
        ends=list(range(self.t+1,self.t+515))
        rows=[dict(self.snap(self.t,end,10),source='live') for end in ends]
        rows.extend([dict(rows[-1],used=11),self.snap(self.t,ends[-1]+1,1)])
        self.assertEqual(self.sync(self.admin_device,snapshots=rows).status_code,200)
        self.assertEqual(scope(),{'account_tag':self.tag,'can_initialize':False,
                                 'quota_anchors':[[300,end] for end in reversed(ends[-512:])]})
        self.assertEqual(self.user.get('/api/account-scope').status_code,401)

    def test_estimate_requires_matching_existing_live_anchor_and_window(self):
        dev=self.admin_device
        t=self.t
        end=t+60
        anchor=[300,end]
        row=dict(self.use('estimated',t-10,100),estimate=anchor)
        sample=self.snap(t-20,end,2)
        self.assertEqual(self.sync(dev,snapshots=[sample]).status_code,200)
        live=dict(sample,source='live')
        # A log sample or a live reading in the very same batch cannot authorize a replay.
        for snapshots in ([],[live]):
            self.assertEqual(self.sync(dev,[row],snapshots).status_code,409)
        self.assertEqual(self.sync(dev,snapshots=[live]).status_code,200)
        for hint in (None,True,300,[],[300],[300,end,1],{'minutes':300,'reset':end},
                     [True,end],[300.0,end],[300,float(end)],['300',end],[300,False],
                     [300,str(end)],[600,end],[300,10**100]):
            with self.subTest(hint=hint):
                self.assertEqual(self.sync(dev,[dict(row,estimate=hint)]).status_code,400)
        for hint in ([300,end+1],[10080,end]):
            self.assertEqual(self.sync(dev,[self.use('rollback',t,40),dict(row,estimate=hint)],
                                       collector_version=3).status_code,409)
        for ts in (end-300*60-1,end):
            self.assertEqual(self.sync(dev,[dict(row,ts=ts)]).status_code,400)
        with server.app.app_context():
            self.assertEqual(server.db().execute('SELECT count(*) FROM scoped_usage').fetchone()[0],0)
            self.assertIsNone(server.db().execute('SELECT collector_version FROM devices WHERE id=?',
                              (dev['device_id'],)).fetchone()[0])
        for ts in (end-300*60,end-1):
            self.assertEqual(self.sync(dev,[dict(row,id=str(ts),ts=ts)]).status_code,200)

    def test_estimate_totals_replay_and_exact_upgrade(self):
        a=self.device(self.user,'one')
        b=self.device(self.user,'two')
        t=self.t
        end=t+9000
        old=end-300*60
        samples=[dict(self.snap(ts,reset,n),source='live')
                 for ts,reset,n in [(old-10,old,10),(t-100,end,0),(t,end,15)]]
        self.assertEqual(self.sync(self.admin_device,snapshots=samples).status_code,200)
        exact=dict(self.use('A',t-50,100),model='real')
        estimate=dict(exact,model='guess',estimate=[300,end])
        history=dict(self.use('history',old-10,60),estimate=[300,old])
        other=dict(self.use('B',t-40,50),estimate=[300,end])
        for _ in range(2):
            self.assertEqual(self.sync(a,[estimate,history],collector_version=3).status_code,200)
            self.assertEqual(self.sync(b,[other]).status_code,200)
        def details():
            guest=next(m for m in self.admin.get('/api/dashboard').json['members'] if m['id']==self.guestid)
            return guest,next(d for d in guest['devices'] if d['id']==a['device_id'])
        for dev,bad in [(b,exact),(a,dict(exact,ts=t-51)),(a,dict(exact,input=101)),
                        (a,dict(exact,cached=1)),(a,dict(exact,output=2))]:
            self.assertEqual(self.sync(dev,[bad]).status_code,200)
        guest,device=details()
        self.assertEqual(guest['cycle']['estimated_tokens'],150)
        self.assertEqual(guest['cycle']['tokens'],150)
        self.assertEqual(device['cycle'],{'tokens':100,'estimated_tokens':100,'pct':10})
        self.assertEqual(device['estimated_tokens_all'],160)
        self.assertEqual(device['periods']['all'],160)
        self.assertEqual(device['collector_version'],3)
        self.assertEqual(self.sync(a,[exact,estimate,exact]).status_code,200)
        guest,device=details()
        self.assertEqual(guest['cycle']['estimated_tokens'],50)
        self.assertEqual(guest['cycle']['tokens'],150)
        self.assertEqual(device['cycle'],{'tokens':100,'pct':10})
        self.assertEqual(device['estimated_tokens_all'],60)
        self.assertEqual(guest['cycle']['models'][0]['model'],'real')
        with server.app.app_context():
            self.assertEqual(server.db().execute("""SELECT estimate_minutes,estimate_reset FROM scoped_usage
                                WHERE id='A'""").fetchone()[:],(None,None))

    def test_early_reset_supersedes_delayed_estimates_but_small_corrections_do_not(self):
        t=self.t
        dev=self.admin_device
        def live(reset):
            return dict(self.snap(t,reset,5),source='live')
        def values():
            owner=next(m for m in self.admin.get('/api/dashboard').json['members'] if m['id']!=self.guestid)
            return owner['cycle']['tokens'],owner['periods']['all']
        end=t+2000
        self.assertEqual(self.sync(dev,snapshots=[live(end),live(end+1)]).status_code,200)
        row=dict(self.use('delayed',t-100,100),estimate=[300,end])
        self.assertEqual(self.sync(dev,[row,self.use('exact',t-90,20)]).status_code,200)
        self.assertEqual(values(),(120,120))
        self.assertEqual(self.sync(dev,snapshots=[live(t+10000)]).status_code,200)
        self.assertEqual(self.sync(dev,[dict(row,id='another')]).status_code,200)
        self.assertEqual(values(),(20,20))

    def test_v2_schema_upgrade_preserves_bindings_usage_and_old_clients(self):
        dev=self.admin_device
        t=self.t
        self.assertEqual(self.sync(dev,[self.use('old',t,100)],[self.snap(t,t+9000,5)]).status_code,200)
        with server.app.app_context():
            store=server.db()
            store.execute('DROP VIEW attributable_usage')
            for column in ('estimate_minutes','estimate_reset'):
                store.execute('ALTER TABLE scoped_usage DROP COLUMN '+column)
            store.execute('ALTER TABLE devices DROP COLUMN collector_version')
            store.commit()
            for _ in range(2):
                server.initialize()
            self.assertEqual(store.execute('PRAGMA foreign_key_check').fetchall(),[])
            self.assertEqual(store.execute('SELECT input,estimate_minutes,estimate_reset FROM scoped_usage')
                             .fetchone()[:],(99,None,None))
        def details(client):
            return next(d for m in client.get('/api/dashboard').json['members'] for d in m['devices']
                        if d['id']==dev['device_id'])
        for version in (None,True,0,-1,'3',3.0,10**100):
            self.assertEqual(self.sync(dev,collector_version=version).status_code,400)
        self.assertEqual(self.sync(dev,collector_version=3).status_code,200)
        self.assertEqual(self.sync(dev,[self.use('old',t,100),self.use('v2',t,10)]).status_code,200)
        self.assertEqual(details(self.admin)['collector_version'],3)
        self.assertNotIn('collector_version',details(self.user))
        self.assertNotIn('estimated_tokens_all',details(self.admin))
        self.assertEqual(details(self.admin)['periods']['all'],110)

    def test_access_idempotence_and_attribution(self):
        a=self.device(self.admin,'desktop')
        b=self.device(self.user,'laptop')
        c=self.device(self.user,'workstation')
        t=self.t
        reset=t+12000
        # First snapshot was already 10% used. Only the following 20 points can be attributed.
        self.assertEqual(self.sync(a,[self.use('first',t-300,500),self.use('a',t-50,60)],
                                   [self.snap(t-100,reset,10),self.snap(t,reset,30)]).status_code,200)
        self.assertEqual(self.sync(b,[self.use('b',t-70,30)]).status_code,200)
        self.assertEqual(self.sync(c,[self.use('c',t-20,10), self.use('b',t-70,30)]).status_code,200)
        self.assertEqual(self.sync(c,[self.use('c',t-20,10)]).status_code,200)
        limits={'user_id':self.guestid,'short_limit':8,'weekly_limit':None}
        self.assertEqual(self.user.post('/api/limits',json=limits).status_code,403)
        self.assertEqual(server.app.test_client().post('/api/limits',json=limits).status_code,401)
        refusal = self.admin.post('/api/limits',json=limits)
        self.assertEqual((refusal.status_code,refusal.json['error_code']),(409,'limits_read_only'))
        dash=self.user.get('/api/dashboard').json
        self.assertEqual(len(dash['members']),2)
        self.assertEqual(dash['windows']['short']['remaining'],70)
        self.assertEqual(dash['windows']['short']['unattributed'],10)
        guest=next(m for m in dash['members'] if m['name']=='guest')
        self.assertEqual(guest['short'],{'over':False,'pct':8.0,'tokens':40})
        self.assertEqual(guest['periods']['all'],40)
        self.assertIsNone(guest['weekly']['pct'])
        self.assertEqual(len(guest['devices']),3)
        self.assertEqual(self.user.post('/api/revoke',json={'device_id':a['device_id']}).status_code,404)
        self.assertEqual(self.user.post('/api/revoke',json={'device_id':b['device_id']}).status_code,200)
        self.assertEqual(self.sync(b).status_code,401)
        self.assertEqual(self.user.post('/api/invites',json={}).status_code,403)
        self.assertEqual(server.app.test_client().get('/api/dashboard').status_code,401)

    def test_delayed_batches_actual_rollover_and_expired_state(self):
        dev=self.device(self.user,'unit')
        edge=self.t-600
        old_end=edge
        new_end=edge+18000
        self.sync(dev,[],[self.snap(edge+150,new_end,17),self.snap(edge-10,old_end,91)])
        self.sync(dev,[self.use('old',edge-15,100),self.use('new',edge+9,50)],
                  [self.snap(edge+50,new_end-11,8)])
        w=self.user.get('/api/dashboard').json
        guest=next(m for m in w['members'] if m['id']==self.guestid)
        self.assertEqual(guest['short']['tokens'],50)
        self.assertEqual(guest['short']['pct'],17)
        self.assertEqual(w['windows']['short']['start'],edge)
        self.assertEqual(w['windows']['short']['unattributed'],0)
        self.t=new_end+1
        self.assertTrue(self.user.get('/api/dashboard').json['windows']['short']['expired'])

    def test_weekly_corrections_and_late_old_anchor(self):
        dev = self.device(self.user, 'desktop')
        edge = self.t - 7200
        end = edge + 7*86400 + 23
        def week(ts, reset, used):
            return dict(ts=ts, window_minutes=10080, used=used, reset=reset)
        # The old and new windows overlap for a few seconds across clients.
        # The old reading even has a later observation than the first new one.
        snapshots = [week(edge-90,edge,92), week(edge+1,end,1),
                     week(edge+3,edge+4,93)]
        usage = [self.use('old',edge-1,50),self.use('new',edge+8,200)]
        self.assertEqual(self.sync(dev,usage,snapshots).status_code,200)
        dash = self.user.get('/api/dashboard').json
        self.assertEqual(dash['windows']['weekly']['reset'],end)
        self.assertEqual(dash['windows']['weekly']['used'],1)
        self.assertNotIn(93,[s['used'] for s in dash['history']])
        self.assertEqual(self.sync(dev,[],[week(edge+4800,end,13), week(edge+4850,end,12),
                    week(edge+4900,end,14), week(edge+4950,end,13)]).status_code,200)
        dash = self.user.get('/api/dashboard').json
        window = dash['windows']['weekly']
        self.assertEqual(window['start'],edge)
        self.assertEqual(window['first_observed'],edge+1)
        self.assertEqual(window['unattributed'],0)
        self.assertEqual(window['used'],13)
        guest = next(m for m in dash['members'] if m['id']==self.guestid)
        self.assertEqual(guest['weekly']['tokens'],200)
        self.assertEqual(guest['weekly']['pct'],13)

    def test_single_cycle_and_device_share_visible_to_other_member(self):
        desktop = self.device(self.admin,'test desktop')
        laptop = self.device(self.user,'laptop')
        t = self.t
        end = t+9000
        week_end = t+360000
        def week(ts, used):
            return dict(ts=ts,window_minutes=10080,used=used,reset=week_end)
        self.sync(desktop,[self.use('pc',t-20,80)],[self.snap(t-100,end,0),
                  self.snap(t,end,11),week(t-100,0),week(t,35)])
        self.sync(laptop,[self.use('lap',t-20,20)])
        data=self.user.get('/api/dashboard').json
        self.assertEqual(data['cycle']['used'],35)
        self.assertEqual({h['window_minutes'] for h in data['history']},{10080})
        owner=next(m for m in data['members'] if m['name']=='admin')
        dev=next(d for d in owner['devices'] if d['name']=='test desktop')
        self.assertEqual(dev['cycle'],{'tokens':80,'pct':28})
        guest=next(m for m in data['members'] if m['id']==self.guestid)
        self.assertEqual(guest['limit'],50)
        self.assertFalse(guest['cycle']['over'])
        self.t=t+3600
        self.sync(laptop,[],[self.snap(self.t,end,14)])
        self.assertEqual(self.user.get('/api/dashboard').json['cycle']['used'],14)
        self.t=week_end+1
        data=self.user.get('/api/dashboard').json
        self.assertIsNone(data['cycle'])
        self.assertTrue(data['pending_reset'])
        self.assertIsNone(data['members'][0]['devices'][0]['cycle']['pct'])

    def test_share_tracks_joined_members_and_preserves_legacy_settings(self):
        with patch.dict(os.environ,TOKEN_DB=os.path.join(self.tmp.name,'one-member.sqlite')):
            with server.app.app_context():
                server.initialize()
                with server.db():
                    uid=server.db().execute("""INSERT INTO users(name,password,admin,short_limit,weekly_limit)
                                             VALUES ('host','',1,7,9)""").lastrowid
                    login_code,_=server.mint_login_code(uid)
            admin=server.app.test_client()
            admin.post('/api/device-login',json={'code':login_code})
            def check(expected_count):
                members=admin.get('/api/dashboard').json['members']
                self.assertEqual(len(members),expected_count)
                for m in members:
                    self.assertEqual([m[k] for k in ('limit','short_limit','weekly_limit')],[100/expected_count]*3)
            check(1)
            invite=admin.post('/api/invites',json={}).json['code']
            check(1)
            for name in ('desktop','laptop'):
                self.device(admin,name)
            check(1)
            read_only=admin.post('/api/limits',json={'user_id':uid,'limit':1})
            self.assertEqual(read_only.status_code,409)
            with server.app.app_context():
                old=server.db().execute('SELECT short_limit,weekly_limit FROM users WHERE id=?',(uid,)).fetchone()
                self.assertEqual(tuple(old),(7,9))
            guest=server.app.test_client()
            guest.post('/api/register',json={'code':invite,'name':'guest'})
            check(2)
            invite=admin.post('/api/invites',json={}).json['code']
            guest.post('/api/enroll-device',json={'code':invite,'name':'new','device_name':'pc'})
            check(3)

    def test_fractional_equal_share_controls_reminders_for_each_window(self):
        owner=self.device(self.admin,'desk')
        t=self.t
        end=t+6000
        quota=100/3
        def weekly(ts,used):
            return dict(ts=ts,window_minutes=10080,used=used,reset=t+604000)
        result=self.sync(owner,[self.use('first',t-30,64)],
                         [self.snap(t-60,end,0),self.snap(t,end,quota-0.00001),
                          weekly(t-60,0),weekly(t,quota)])
        self.assertEqual(result.status_code,200)
        def owner_stats():
            return next(m for m in self.admin.get('/api/dashboard').json['members'] if m['name']=='admin')
        self.assertFalse(owner_stats()['weekly']['over'])
        invite=self.admin.post('/api/invites',json={}).json['code']
        server.app.test_client().post('/api/enroll-device',json={'code':invite,'name':'third','device_name':'pc'})
        owner_view=owner_stats()
        self.assertFalse(owner_view['short']['over'])
        self.assertTrue(owner_view['weekly']['over'])
        self.assertTrue(owner_view['cycle']['over'])
        # The collector keeps reporting after reaching an agreed share.
        self.t+=60
        self.assertEqual(self.sync(owner,[self.use('after',self.t-20,64)],
                                  [weekly(self.t,quota+1)]).status_code,200)
        self.assertEqual(owner_stats()['cycle']['tokens'],128)

    def test_account_binding_source_priority_and_legacy_compatibility(self):
        dev = self.device(self.user,'tagged')
        other = self.device(self.admin,'second')
        def upload(device, data):
            return self.admin.post('/api/sync',json=data,
                                   headers={'Authorization':'Bearer '+device['token']})
        row = self.snap(self.t,self.t+9000,25)
        self.assertEqual(upload(dev,{'snapshots':[row]}).status_code,409)
        live = dict(row,source='live')
        self.assertEqual(upload(dev,{'snapshots':[live], 'account_tag':self.tag}).status_code,409)
        self.assertEqual(self.sync(dev,snapshots=[live]).status_code,200)
        self.assertEqual(self.sync(dev,snapshots=[row,dict(row,used=26)]).status_code,200)
        dash = self.user.get('/api/dashboard').json
        self.assertEqual(dash['windows']['short']['source'],'live')
        self.assertEqual(dash['windows']['short']['used'],25)
        self.assertEqual([(h['source'],h['used']) for h in dash['history']],[('live',25)])
        self.assertEqual(upload(other,{'account_tag':'b'*64,'usage':[self.use('bad',self.t-10,500)]}).status_code,409)
        self.assertEqual(upload(other,{'account_tag':'raw-account-id'}).status_code,400)
        self.assertEqual(self.sync(other,snapshots=[dict(row,source='unknown')]).status_code,400)
        correct=dict(scope_version=2,account_tag=self.tag,usage=[dict(self.use('clean',self.t,64),account_tag=self.tag)])
        for foreign in (dict(row,account_tag='b'*64),row):
            self.assertEqual(upload(other,dict(correct,snapshots=[foreign])).status_code,409)
        self.assertEqual(upload(other,dict(correct,account_tag='b'*64)).status_code,409)
        self.assertEqual(upload(other,dict(correct,usage=[dict(self.use('foreign',self.t,64),account_tag='b'*64)])).status_code,409)
        self.assertEqual(upload(other,dict(correct,scope_version=1)).status_code,409)
        dash = self.user.get('/api/dashboard').json
        self.assertTrue(all(m['periods']['all']==0 for m in dash['members']))
        self.assertEqual(upload(other,{'account_tag':'A'*64}).status_code,200)
        with server.app.app_context():
            self.assertEqual(server.db().execute('select count(*) from scoped_snapshots').fetchone()[0],2)

    def test_only_admin_device_can_pin_a_fresh_scope(self):
        with server.app.app_context(),server.db():
            server.db().execute('DELETE FROM account_binding')
        guest=self.device(self.user,'new')
        anon=server.app.test_client()
        adm={'Authorization':'Bearer '+self.admin_device['token']}
        member={'Authorization':'Bearer '+guest['token']}
        self.assertEqual(self.admin.get('/api/account-scope').status_code,401)
        self.assertEqual(anon.get('/api/account-scope',headers=member).json,{'account_tag':None,'can_initialize':False})
        self.assertEqual(anon.get('/api/account-scope',headers=adm).json,{'account_tag':None,'can_initialize':True})
        self.assertEqual(self.sync(guest,usage=[self.use('early',self.t,50)]).status_code,409)
        self.assertEqual(anon.post('/api/account-scope',headers=member,json={'account_tag':self.tag}).status_code,403)
        self.assertEqual(anon.post('/api/account-scope',headers=adm,json={'account_tag':'bad'}).status_code,400)
        def pin(tag):
            return server.app.test_client().post('/api/account-scope',headers=adm,json={'account_tag':tag})
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies=list(pool.map(pin,[self.tag,'b'*64]))
        self.assertEqual(sorted(r.status_code for r in replies),[200,409])
        expected=next(r.json for r in replies if r.status_code==200)
        self.assertFalse(expected['can_initialize'])
        self.assertEqual(pin(expected['account_tag']).json,expected)
        self.assertEqual(anon.get('/api/account-scope',headers=member).json,expected)
        self.admin.post('/api/revoke',json={'device_id':guest['device_id']})
        self.assertEqual(anon.get('/api/account-scope',headers=member).status_code,401)

    def test_unscoped_history_is_preserved_but_only_a_verified_replay_counts(self):
        dev=self.device(self.user,'old')
        with server.app.app_context():
            store=server.db()
            # Recreate the last pre-scope layout, including its existing account pin.
            store.execute('DROP VIEW attributable_usage')
            store.execute('DROP TABLE scoped_usage')
            store.execute('DROP TABLE scoped_snapshots')
            store.execute('DROP INDEX account_binding_tag')
            store.execute('CREATE TABLE snapshots(ts,minutes,used,reset,source,PRIMARY KEY(minutes,ts,reset,used))')
            store.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)',(self.t,300,91,self.t+9000,'live'))
            store.execute('CREATE TABLE usage(id TEXT PRIMARY KEY,device_id,ts,input,cached,output,model)')
            store.execute('INSERT INTO usage VALUES(?,?,?,?,?,?,?)',('replay',dev['device_id'],self.t-30,5000,0,1,'foreign-model'))
            store.commit()
            server.initialize()
            server.initialize()
            self.assertEqual(server.pinned_account(),self.tag)
        dash = self.user.get('/api/dashboard').json
        self.assertIsNone(dash['cycle'])
        self.assertEqual(dash['history'],[])
        self.assertTrue(all(m['periods']['all']==0 for m in dash['members']))
        for _ in range(2):
            self.assertEqual(self.sync(dev,[dict(self.use('replay',self.t-30,50),model='gpt-5')],
                                [self.snap(self.t-60,self.t+9000,0),self.snap(self.t,self.t+9000,10)]).status_code,200)
        dash=self.user.get('/api/dashboard').json
        guest=next(m for m in dash['members'] if m['id']==self.guestid)
        self.assertEqual(guest['periods']['all'],50)
        self.assertEqual([r['model'] for r in guest['cycle']['models']],['gpt-5'])
        self.assertEqual({r['used'] for r in dash['history']},{0,10})
        with server.app.app_context():
            self.assertEqual(server.db().execute('SELECT input,model FROM usage').fetchone()[:],(5000,'foreign-model'))
            self.assertEqual(server.db().execute('SELECT used,source FROM snapshots').fetchone()[:],(91,'live'))
            self.assertEqual(server.db().execute('SELECT account_tag FROM scoped_usage').fetchone()[0],self.tag)

    def test_device_login_reopen_and_revoke(self):
        browser = server.app.test_client()
        device = self.device(self.admin,'personal')
        header = {'Authorization':'Bearer '+device['token']}
        self.assertEqual(browser.post('/api/login',json={'name':'admin','password':'secret123'}).status_code,404)
        self.assertEqual(browser.post('/api/device-login-code',json={}).status_code,401)
        def issue():
            return browser.post('/api/device-login-code',headers=header,json={}).json['code']
        code=issue()
        self.t+=server.LOGIN_CODE_TTL+1
        self.assertEqual(browser.post('/api/device-login',json={'code':code}).status_code,400)
        code=issue()
        self.assertEqual(browser.post('/api/device-login',json={'code':code}).json['user']['name'],'admin')
        self.assertEqual(browser.post('/api/device-login',json={'code':code}).status_code,400)
        self.t+=500*86400
        response=browser.get('/api/me')
        self.assertEqual(response.json['user']['name'],'admin')
        self.assertIn('HttpOnly',response.headers['Set-Cookie'])
        self.assertIn('Max-Age='+str(server.BROWSER_COOKIE_AGE),response.headers['Set-Cookie'])
        code=issue()
        self.assertEqual(self.admin.post('/api/revoke',json={'device_id':device['device_id']}).status_code,200)
        self.assertIsNone(browser.get('/api/me').json['user'])
        self.assertEqual(browser.post('/api/device-login',json={'code':code}).status_code,400)
        self.assertEqual(browser.post('/api/device-login-code',headers=header,json={}).status_code,401)

    def test_rename_admin_preserves_bound_device_sessions(self):
        args=['server.py','rename-admin','--from-name','admin','--name','小禾']
        with patch('sys.argv',args):
            server.main()
            server.main()
        self.assertEqual(self.admin.get('/api/me').json['user']['name'],'小禾')
        self.assertEqual(self.user.get('/api/me').json['user']['name'],'guest')

    def test_invite_then_pair_on_another_browser(self):
        first, second = server.app.test_client(), server.app.test_client()
        invite = self.admin.post('/api/invites',json={}).json['code']
        request = dict(code=invite, name='guest', device_name='手机', kind='invite')
        self.assertEqual(first.post('/api/join-browser',json=dict(request,kind='pair')).status_code,400)
        self.assertEqual(first.post('/api/join-browser',json=request).status_code,409)
        request['name']='晨晨'
        new = first.post('/api/join-browser',json=request)
        self.assertEqual(new.status_code,200)
        self.assertEqual(set(new.json),{'user','device_id'})
        self.assertIn('HttpOnly',new.headers['Set-Cookie'])
        self.assertIn('Max-Age='+str(server.BROWSER_COOKIE_AGE),new.headers['Set-Cookie'])
        self.assertEqual(second.post('/api/join-browser',json=request).status_code,400)
        code = first.post('/api/pair-codes',json={}).json['code']
        self.assertRegex(code,r'^[0-9]{10}$')
        request = dict(code=code[:5]+'-'+code[5:], name='冒名', device_name='平板', kind='pair')
        self.assertEqual(second.post('/api/join-browser',json=dict(request,kind='invite')).status_code,400)
        paired = second.post('/api/join-browser',json=request).json
        self.assertEqual(paired['user'],new.json['user'])
        self.assertNotEqual(paired['device_id'],new.json['device_id'])
        self.assertEqual(first.post('/api/enroll-device',json=request).status_code,400)
        self.t+=4000
        def devices(client):
            members = client.get('/api/dashboard').json['members']
            self.assertEqual(len(members),3)
            return next(m for m in members if m['name']=='晨晨')['devices']
        self.assertEqual([d['kind'] for d in devices(first)],['browser','browser'])
        self.assertEqual(len(devices(self.admin)),2)
        self.assertEqual(devices(self.user),[])
        self.assertEqual(second.get('/api/dashboard').json['current_device_id'],paired['device_id'])
        renamed = dict(device_id=paired['device_id'],name='我的平板')
        self.assertEqual(first.post('/api/rename-device',json=renamed).status_code,200)
        self.assertEqual(devices(second)[1]['name'],'我的平板')
        self.assertEqual(self.user.post('/api/rename-device',json=renamed).status_code,404)
        other = second.post('/api/pair-codes',json={}).json['code']
        self.assertEqual(first.post('/api/revoke',json={'device_id':paired['device_id']}).status_code,200)
        self.assertIsNone(second.get('/api/me').json['user'])
        self.assertEqual(second.post('/api/join-browser',json=dict(request,code=other)).status_code,400)
        self.assertEqual(len(devices(first)),1)
        computer = self.device(first,'电脑')
        self.assertEqual(self.sync(computer).status_code,200)
        unused = first.post('/api/pair-codes',json={}).json['code']
        self.assertEqual(first.post('/api/logout',json={}).status_code,200)
        self.assertEqual(second.post('/api/join-browser',json=dict(request,code=unused)).status_code,400)
        self.assertEqual([d['kind'] for d in devices(self.admin)],['collector'])

    def test_pair_expiry_revocation_and_collector_compatibility(self):
        other=server.app.test_client()
        request=dict(device_name='书房',kind='pair')
        issued=self.admin.post('/api/pair-codes',json={}).json
        self.assertEqual(issued['expires'],self.t+1200)
        self.t=issued['expires']
        self.assertEqual(other.post('/api/join-browser',json=dict(request,code=issued['code'])).status_code,400)
        code=self.admin.post('/api/pair-codes',json={}).json['code']
        linked=other.post('/api/enroll-device',json=dict(request,code=code[:5]+' '+code[5:]))
        self.assertEqual(linked.json['username'],'admin')
        pending=self.admin.post('/api/pair-codes',json={}).json['code']
        self.admin.post('/api/revoke',json={'device_id':self.admin_device['device_id']})
        self.assertEqual(other.post('/api/enroll-device',json=dict(request,code=pending)).status_code,400)

    def test_device_rename_scope_and_data_preservation(self):
        desktop = self.device(self.user,'old')
        request = dict(device_id=desktop['device_id'],name=' 新电脑 ')
        self.assertEqual(self.sync(desktop,[self.use('t',self.t,5000)]).status_code,200)
        for name in ('  ', 'n'*65, 'bad\nname', '\u007f', '\ud800'):
            self.assertEqual(self.user.post('/api/rename-device',json=dict(request,name=name)).status_code,400)
        self.assertEqual(server.app.test_client().post('/api/rename-device',json=request).status_code,401)
        self.assertEqual(self.user.post('/api/rename-device',json=dict(request,device_id=self.admin_device['device_id'])).status_code,404)
        self.assertEqual(self.user.post('/api/rename-device',json=request).json,
                         dict(ok=True,name='新电脑',device_id=desktop['device_id']))
        self.assertEqual(self.admin.post('/api/rename-device',json=dict(request,name='改名')).status_code,200)
        self.assertEqual(self.sync(desktop).status_code,200)
        dashboard=self.user.get('/api/dashboard').json
        renamed=next(d for m in dashboard['members'] for d in m['devices'] if d['id']==desktop['device_id'])
        self.assertEqual((renamed['name'],renamed['periods']['all']),('改名',5000))
        self.user.post('/api/revoke',json=request)
        self.assertEqual(self.admin.post('/api/rename-device',json=request).status_code,404)

    def test_web_and_collector_race_for_one_pair_code(self):
        code = self.user.post('/api/pair-codes',json={}).json['code']
        def bind(route):
            return server.app.test_client().post('/api/'+route,
                    json=dict(code=code,kind='pair',device_name='one')).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(bind,['join-browser','enroll-device'])),[200,400])

    def test_invite_enrolls_once_and_recovers_interrupted_response(self):
        browser = server.app.test_client()
        code = self.admin.post('/api/invites',json={}).json['code']
        secret = secrets.token_urlsafe(32)
        body = dict(code=code,name='小马',device_name='书房',enrollment_secret=secret)
        def enroll(_):
            return server.app.test_client().post('/api/enroll-device',json=body).json
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, retry = pool.map(enroll, range(2))
        self.assertEqual(first, retry)
        self.assertEqual(first['username'],'小马')
        self.assertEqual(first['token'],secret)
        self.assertEqual(self.sync(first).status_code,200)
        retry_body={k:v for k,v in body.items() if k!='name'}
        self.assertEqual(browser.post('/api/enroll-device',json=retry_body).json,first)
        self.assertEqual(browser.post('/api/enroll-device',json=dict(body,enrollment_secret=secrets.token_urlsafe(32))).status_code,400)
        self.assertEqual(self.admin.post('/api/revoke',json={'device_id':first['device_id']}).status_code,200)
        self.assertEqual(browser.post('/api/enroll-device',json=body).status_code,400)

    def test_enrollment_creates_a_distinct_member_or_pairs_an_existing_one(self):
        browser = server.app.test_client()
        def new_code(**options):
            return self.admin.post('/api/invites',json=options).json['code']
        def enroll(code, **fields):
            return browser.post('/api/enroll-device',json=dict(code=code,device_name='电脑',**fields))
        code = new_code(name='管理员旧版表单代填')
        for fields, status, reason in [
            ({},422,'name_required'), ({'name':'  '},422,'name_required'),
            ({'name':'太'*65},422,'name_invalid'), ({'name':'内\n部换行'},422,'name_invalid'),
            ({'name':' GUEST '},409,'name_taken')]:
            result=enroll(code,**fields)
            self.assertEqual((result.status_code,result.json['error_code']),(status,reason))
        invalid=enroll('invalid',name='guest')
        self.assertEqual(invalid.status_code,400)
        self.assertNotIn('error_code',invalid.json)
        with server.app.app_context():
            self.assertIsNone(server.db().execute('SELECT member_name FROM codes WHERE hash=?',
                              (server.digest(code),)).fetchone()[0])
        self.assertEqual(enroll(code,name='  我自己选的  ').json['username'],'我自己选的')
        self.assertEqual(enroll(code).status_code,400)
        pair = self.user.post('/api/pair-codes',json={}).json['code']
        self.assertEqual(enroll(pair).json['username'],'guest')
        other = self.user.post('/api/pair-codes',json={}).json['code']
        self.assertEqual(enroll(other,name='代替成员').json['username'],'guest')

    def test_legacy_named_invite_uses_member_chosen_name(self):
        browser=server.app.test_client()
        for route in ('register','enroll-device'):
            code=self.admin.post('/api/invites',json={}).json['code']
            with server.app.app_context(),server.db():
                server.db().execute('UPDATE codes SET member_name=? WHERE hash=?',
                                    ('以前预填的名字',server.digest(code)))
            body=dict(code=code,device_name='电脑')
            def submit(**fields):
                return browser.post('/api/'+route,json=dict(body,**fields))
            self.assertEqual(submit().json['error_code'],'name_required')
            self.assertEqual(submit(name='guest').json['error_code'],'name_taken')
            response=submit(name='  自选-'+route+' ').json
            actual=response['user']['name'] if route=='register' else response['username']
            self.assertEqual(actual,'自选-'+route)

    def test_legacy_invite_device_and_pair_survive_migration(self):
        filename=os.path.join(self.tmp.name,'older.sqlite')
        with patch.dict(os.environ,TOKEN_DB=filename):
            with server.app.app_context():
                conn=server.db()
                conn.executescript("""
                    CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
                        password TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0, short_limit REAL, weekly_limit REAL);
                    CREATE TABLE devices (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users,
                        name TEXT NOT NULL, secret TEXT UNIQUE NOT NULL, last_sync INTEGER, revoked INTEGER NOT NULL DEFAULT 0);
                    CREATE TABLE codes (hash TEXT PRIMARY KEY, kind TEXT NOT NULL,
                        user_id INTEGER NOT NULL REFERENCES users, expires INTEGER NOT NULL);
                    INSERT INTO users(name,password) VALUES ('old guest','');
                """)
                with conn:
                    conn.execute("INSERT INTO devices(user_id,name,secret) VALUES (1,'old device',?)",
                                 (server.digest('old-token'),))
                    for kind in ('invite','pair'):
                        conn.execute('INSERT INTO codes VALUES (?,?,1,?)',(server.digest(kind),kind,self.t+600))
                server.initialize()
                server.initialize()
            browser=server.app.test_client()
            self.assertEqual(browser.post('/api/sync',json={},headers={'Authorization':'Bearer old-token'}).status_code,200)
            self.assertEqual(browser.post('/api/enroll-device',
                             json={'code':'invite','device_name':'work','name':'new guest'}).json['username'],'new guest')
            self.assertIsNotNone(browser.post('/api/pair',json={'code':'pair','name':'home'}).json['token'])

    def test_parallel_invite_consumption_creates_one_user_and_device(self):
        code=self.admin.post('/api/invites',json={}).json['code']
        def enroll(device):
            return server.app.test_client().post('/api/enroll-device',json=dict(code=code,name='新成员',device_name=device)).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses=list(pool.map(enroll,('电脑一','电脑二')))
        self.assertEqual(sorted(statuses),[200,400])
        with server.app.app_context():
            count=server.db().execute('''SELECT COUNT(*) FROM devices d JOIN users u ON u.id=d.user_id
                                      WHERE u.name=?''',('新成员',)).fetchone()[0]
            self.assertEqual(count,1)

    def test_two_invites_racing_for_one_name_can_retry(self):
        codes=[self.admin.post('/api/invites',json={}).json['code'] for _ in range(2)]
        def enroll(code):
            response=server.app.test_client().post('/api/enroll-device',json=dict(code=code,name='同名',device_name='pc'))
            return code,response
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts=list(pool.map(enroll,codes))
        self.assertEqual(sorted(response.status_code for _,response in attempts),[200,409])
        code,failed=next((c,r) for c,r in attempts if r.status_code==409)
        self.assertEqual(failed.json['error_code'],'name_taken')
        self.assertEqual(server.app.test_client().post('/api/enroll-device',
                         json=dict(code=code,name='我的另一个昵称',device_name='pc')).json['username'],'我的另一个昵称')

    def test_browser_request_only_completes_in_requesting_browser_once(self):
        one,two = server.app.test_client(),server.app.test_client()
        start=one.post('/api/browser-start',json={})
        data=start.json
        self.assertIn('HttpOnly',start.headers['Set-Cookie'])
        self.assertEqual(len(data['challenge']),43)
        self.assertRegex(data['compare'],r'^\d{6}$')
        self.assertNotEqual(data['ticket'],data['challenge'])
        poll=dict(ticket=data['ticket'])
        approve=dict(challenge=data['challenge'],compare=data['compare'])
        self.assertEqual(one.post('/api/browser-finish',json=poll).json,{'pending':True})
        self.assertEqual(two.post('/api/browser-finish',json=poll).status_code,400)
        device=self.device(self.user,'office')
        auth={'Authorization':'Bearer '+device['token']}
        self.assertEqual(two.post('/api/browser-approve',json=approve).status_code,401)
        wrong=str((int(data['compare'])+1)%1000000).zfill(6)
        self.assertEqual(two.post('/api/browser-approve',json=dict(approve,compare=wrong),headers=auth).status_code,400)
        self.assertEqual(two.post('/api/browser-approve',json=approve,headers=auth).status_code,200)
        different = self.device(self.admin,'home')
        self.assertEqual(two.post('/api/browser-approve',json=approve,
                                  headers={'Authorization':'Bearer '+different['token']}).status_code,400)
        self.assertEqual(two.post('/api/browser-finish',json=poll).status_code,400)
        self.assertTrue(one.post('/api/browser-finish',json=poll).json['ok'])
        self.assertEqual(one.get('/api/me').json['user']['name'],'guest')
        self.assertEqual(one.post('/api/browser-finish',json=poll).status_code,400)
        self.user.post('/api/revoke',json=dict(device_id=device['device_id']))
        self.assertIsNone(one.get('/api/me').json['user'])

    def test_expired_or_revoked_device_approval_cannot_log_in(self):
        browser=server.app.test_client()
        device=self.device(self.user,'unit')
        header={'Authorization':'Bearer '+device['token']}
        for expired in (True, False):
            req=browser.post('/api/browser-start',json={}).json
            approval=dict(challenge=req['challenge'],compare=req['compare'])
            self.assertEqual(browser.post('/api/browser-approve',json=approval,headers=header).status_code,200)
            if expired:
                self.t+=121
            else:
                self.user.post('/api/revoke',json=dict(device_id=device['device_id']))
            self.assertEqual(browser.post('/api/browser-finish',json=dict(ticket=req['ticket'])).status_code,400)
            self.assertIsNone(browser.get('/api/me').json['user'])

    def test_manual_and_link_codes(self):
        dev=self.device(self.user,'manual')
        headers={'Authorization':'Bearer '+dev['token']}
        browser=server.app.test_client()
        def issue(body):
            return self.user.post('/api/device-login-code',headers=headers,json=body)
        def redeem(code):
            return browser.post('/api/device-login',json={'code':code})
        self.assertEqual(issue({'manual':'yes'}).status_code,400)
        data=issue({'manual':True}).json
        self.assertRegex(data['code'],r'^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){2}$')
        self.assertEqual(data['expires'],self.t+120)
        self.assertEqual(redeem(data['code'].lower().replace('-',' ')).json['user']['id'],self.guestid)
        self.assertEqual(redeem(data['code']).status_code,400)
        code=issue({'manual':True}).json['code']
        self.assertEqual(redeem(code.replace('-','')).status_code,200)
        code=issue({'manual':True}).json['code']
        self.t+=121
        self.assertEqual(redeem(code).status_code,400)
        code=issue({}).json['code']
        self.assertEqual(len(code),43)
        self.assertEqual(redeem(code+' ').status_code,400)
        self.assertEqual(redeem(code).status_code,200)

    def test_validation_is_atomic(self):
        d=self.device(self.user,'box')
        bad=self.use('zero',self.t-1,20)
        bad['cached']=300
        self.assertEqual(self.sync(d,[self.use('first',self.t-5,500),bad]).status_code,400)
        dash=self.admin.get('/api/dashboard').json
        self.assertTrue(all(m['periods']['all']==0 for m in dash['members']))
        self.assertIsNone(dash['windows']['short'])
        self.assertEqual(self.admin.post('/api/logout',data='{}',content_type='text/plain').status_code,415)

    def test_historical_model_weights_and_device_allocation(self):
        a=self.device(self.admin,'a')
        b=self.device(self.user,'b')
        t=self.t
        old_end=t-600
        reset=old_end+7*86400
        def weekly(ts,used,end):
            return dict(ts=ts,window_minutes=10080,used=used,reset=end,source='live')
        start=old_end-4200
        samples=[weekly(start,10,old_end)]
        used=10
        usage=[]
        for i in range(12):
            ts=start+(i+1)*300
            model='small' if i%2==0 else 'large'
            used+=1 if model=='small' else 3
            samples.append(weekly(ts,used,old_end))
            usage.append(dict(self.use(str(i),ts-10,100),model=model))
        samples.extend([weekly(old_end+1,0,reset),weekly(t,15,reset)])
        usage.extend([dict(self.use('new-a',t-60,100),model='small'),
                      self.use('unknown',t-55,50)])
        self.assertEqual(self.sync(a,usage,samples).status_code,200)
        self.assertEqual(self.sync(b,[dict(self.use('new-b',t-50,100),model='large')]).status_code,200)
        def dashboard():
            return self.user.get('/api/dashboard').json
        data=dashboard()
        info=data['cycle']['attribution']
        self.assertEqual(info['method'],'historical')
        self.assertEqual(info['samples'],12)
        self.assertEqual(info['coverage'],0.8)
        self.assertGreater(info['weights']['large'],2*info['weights']['small'])
        details={r['model']:r for r in info['models']}
        self.assertEqual(details[None]['weight'],1)
        self.assertEqual(sum(r['tokens'] for r in info['models']),250)
        self.assertAlmostEqual(sum(r['pct'] for r in info['models']),15)
        guest=next(m for m in data['members'] if m['name']=='guest')
        self.assertAlmostEqual(guest['cycle']['pct'],details['large']['pct'])
        owner=next(m for m in data['members'] if m['name']=='admin')
        owner_models={m['model']:m for m in owner['cycle']['models']}
        self.assertAlmostEqual(owner_models[None]['token_share'],1/3)
        self.assertAlmostEqual(owner_models['small']['pct'],details['small']['pct'])
        self.assertAlmostEqual(sum(m['pct'] for m in owner_models.values()),owner['cycle']['pct'])
        self.assertEqual(data['cycle']['used'],15)
        # Late uploads beyond the latest reading or another window cannot train it.
        self.sync(a,[dict(self.use('future',t+30,10**6),model='large')],[weekly(t+60,45,reset)])
        self.assertEqual(info['weights'],dashboard()['cycle']['attribution']['weights'])

    def test_member_model_drilldown_across_devices_and_snapshot_boundaries(self):
        a=self.device(self.user,'one')
        b=self.device(self.user,'two')
        other=self.device(self.admin,'third')
        t=self.t
        end=t+9000
        start=end-300*60
        def event(key,ts,n,name=None):
            return dict(self.use(key,ts,n),model=name)
        self.sync(a,[event('out',start-1,4000,'a'),event('base',t-101,40,'a'),
                     event('new1',t-50,30,'a'),event('post',t-3,10,'b')],
                  [self.snap(t-100,end,10),self.snap(t-10,end,30)])
        self.sync(b,[event('new2',t-50,20,'a'),event('no-label',t-20,10),
                     event('future',t+1,10000,'b')])
        self.sync(other,[event('peer',t-50,40,'b')])
        data=self.user.get('/api/dashboard').json
        guest=next(m for m in data['members'] if m['name']=='guest')['cycle']
        peer=next(m for m in data['members'] if m['name']=='admin')['cycle']
        self.assertEqual(data['cycle']['unattributed'],10)
        self.assertEqual(guest['tokens'],110)
        self.assertEqual(guest['pct'],12)
        self.assertEqual(guest['models'],[
            {'model':'a','tokens':90,'token_share':90/110,'pct':10},
            {'model':None,'tokens':10,'token_share':10/110,'pct':2},
            {'model':'b','tokens':10,'token_share':10/110,'pct':0}])
        self.assertEqual(peer['models'],[{'model':'b','tokens':40,'token_share':1,'pct':8}])
        self.t=end+1
        self.assertTrue(all(m['cycle']['models']==[] for m in self.user.get('/api/dashboard').json['members']))

    def test_model_enrichment_replay_guard_and_legacy_weights(self):
        a=self.device(self.admin,'a')
        b=self.device(self.user,'b')
        old=self.use('same',self.t-25,100)
        samples=[self.snap(self.t-50,self.t+7200,0),self.snap(self.t,self.t+7200,5)]
        self.sync(a,[old],samples)
        for device,request in [(b,dict(old,model='other')),(a,dict(old,input=101,model='wrong'))]:
            self.assertEqual(self.sync(device,[request]).status_code,200)
        info=self.user.get('/api/dashboard').json['cycle']['attribution']
        self.assertEqual(info['models'],[dict(model=None,tokens=100,pct=5.0,weight=1.0)])
        for model in ['GPT-A','gpt-b',None]:
            self.assertEqual(self.sync(a,[dict(old,model=model)]).status_code,200)
        info=self.user.get('/api/dashboard').json['cycle']['attribution']
        self.assertEqual(info['method'],'tokens')
        self.assertEqual(info['models'],[dict(model='gpt-a',tokens=100,pct=5.0,weight=1.0)])
        self.assertEqual(self.sync(a,[dict(old,model='private message')]).status_code,400)

    def test_model_calibration_adapts_and_avoids_ambiguous_mixtures(self):
        old=self.t-24*86400
        samples=[(old+i,{'large':1.0},0.03) for i in range(8)]
        samples.extend((old+i,{'small':1.0},0.01) for i in range(8))
        first=model_weights(samples,self.t)
        self.assertGreater(first['large'],first['small'])
        # A change in observed relative consumption reverses the estimate over time.
        samples.extend((self.t-i,{'large':1.0},0.01) for i in range(8))
        samples.extend((self.t-i,{'small':1.0},0.03) for i in range(8))
        second=model_weights(samples,self.t)
        self.assertLess(second['large'],second['small'])
        mixed=[(self.t-i,{'large':0.5,'small':0.5},0.02) for i in range(20)]
        self.assertEqual(model_weights(mixed,self.t),{})

if __name__=='__main__':
    unittest.main()
