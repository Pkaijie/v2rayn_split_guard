"""Route conflicts, authorization, rollback and native command ordering, all simulated."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from guard import routes
from guard.network import route_key
from guard.samples import report_fixture
from test_guard import FakeBackend, report, route

ACTIVE = 'ActiveStore'
PERSISTENT = 'PersistentStore'


class CollisionBackend(FakeBackend):
    """A persistent add can hit an existing active row before or after writing."""
    def __init__(self, rows, *, postwrite=False, mirror=True, retry_error=None):
        super().__init__(rows, mirror=mirror)
        self.calls = []
        self.postwrite = postwrite
        self.retry_error = retry_error

    def add(self, row):
        self.calls.append(('add', row['store']))
        if row['store'] == PERSISTENT:
            if any(x['store'] == ACTIVE and routes.endpoint(x) == routes.endpoint(row) for x in self.rows):
                if self.postwrite:
                    self.rows.append(copy.deepcopy(row))
                raise RuntimeError('对象已存在。')
            if self.retry_error:
                raise self.retry_error
        super().add(row)

    def remove(self, row):
        self.calls.append(('remove', row['store']))
        super().remove(row)


class ConflictTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / 'managed.json'
        self.a, self.p = route(), route(store=PERSISTENT)
        blocker = patch('guard.common.subprocess.Popen', side_effect=AssertionError('No native process in tests'))
        blocker.start()
        self.addCleanup(blocker.stop)

    def perform(self, plan, backend, *, check_wlan=False):
        return routes.execute(plan, backend, self.root/'backups', check_wlan, self.ledger)

    def plan(self, *, adopt=True, allow=True, managed=None, rows=None):
        return routes.plan_routes(report([self.a] if rows is None else rows), {}, managed or [],
                                  adopt=adopt, allow_rebuild=allow)

    def test_active_only_direct_add_does_not_claim_unmanaged_counterpart(self):
        backend = FakeBackend([self.a])
        plan = self.plan(adopt=False)
        self.assertFalse(plan['allow_rebuild'])
        result = self.perform(plan, backend)
        self.assertTrue(result['ok'])
        self.assertEqual(backend.mutations, [('add', route_key(self.p))])
        self.assertEqual(json.loads(self.ledger.read_text(encoding='utf-8')), [self.p])

    def test_persistent_only_does_not_claim_unmanaged_counterpart(self):
        plan = self.plan(rows=[self.p], adopt=False)
        self.assertEqual(plan['managed_after'], [self.a])
        backend = FakeBackend([self.p])
        self.assertTrue(self.perform(plan, backend)['ok'])
        self.assertEqual(backend.mutations, [('add', route_key(self.a))])

    def test_postwrite_duplicate_is_verified_without_removing_anything(self):
        backend = CollisionBackend([self.a], postwrite=True)
        result = self.perform(self.plan(allow=False), backend)
        self.assertTrue(result['ok'])
        self.assertEqual(backend.calls, [('add', PERSISTENT)])
        self.assertEqual(routes.signatures(backend.rows), routes.signatures([self.a, self.p]))
        self.assertEqual(json.loads(Path(result['backup']).read_text(encoding='utf-8'))['status'], 'committed')

    def test_rejected_duplicate_preserves_active_without_separate_consent(self):
        for adopt, allow in [(True, False), (False, True), (False, False)]:
            with self.subTest(adopt=adopt, allow=allow):
                backend = CollisionBackend([self.a])
                result = self.perform(self.plan(adopt=adopt, allow=allow), backend)
                self.assertFalse(result['ok'])
                self.assertIn('允许冲突时重建', result['message'])
                self.assertEqual(backend.calls, [('add', PERSISTENT)])
                self.assertEqual(backend.rows, [self.a])

    def test_existing_ownership_is_store_specific(self):
        backend = CollisionBackend([self.a])
        plan = self.plan(adopt=False, managed=[self.p])
        self.assertFalse(plan['allow_rebuild'])
        self.assertFalse(self.perform(plan, backend)['ok'])
        self.assertFalse(backend.mutations)
        old = route(ip='198.51.100.1')
        with self.assertRaisesRegex(ValueError, '未接管'):
            routes.plan_routes(report([old, dict(old, store=PERSISTENT)]), {},
                               [dict(old, store=PERSISTENT)], cleanup=True)

    def test_managed_active_can_be_rebuilt_with_explicit_permission(self):
        backend = CollisionBackend([self.a])
        plan = self.plan(adopt=False, managed=[self.a])
        self.assertTrue(self.perform(plan, backend)['ok'])
        self.assertEqual(backend.calls[:3], [('add', PERSISTENT), ('remove', ACTIVE), ('add', PERSISTENT)])

    def test_mirror_and_non_mirror_both_converge_and_second_run_is_noop(self):
        for mirror in (True, False):
            backend = CollisionBackend([self.a], mirror=mirror)
            result = self.perform(self.plan(), backend)
            self.assertTrue(result['ok'], result['message'])
            self.assertEqual(routes.signatures(backend.rows), routes.signatures([self.a, self.p]))
            self.assertEqual(sum(cmd[0]=='remove' for cmd in backend.calls), 1)
            backend.calls.clear()
            owned = json.loads(self.ledger.read_text(encoding='utf-8'))
            result = self.perform(self.plan(rows=backend.rows, managed=owned), backend)
            self.assertTrue(result['ok'])
            self.assertEqual(backend.calls, [])

    def test_metric_replacement_cannot_bypass_consent(self):
        self.a['metric'] = 30
        backend = CollisionBackend([self.a])
        with self.assertRaisesRegex(ValueError, '授权重建'):
            self.perform(self.plan(allow=False), backend)
        self.assertFalse(backend.calls)
        self.assertTrue(self.perform(self.plan(), backend)['ok'])
        self.assertEqual([r['metric'] for r in backend.rows], [1, 1])

    def test_never_rebuild_a_dynamic_route_or_ambiguous_active_rows(self):
        with self.assertRaisesRegex(ValueError, 'NetMgmt'):
            self.plan(rows=[dict(self.a,protocol=2)])
        with self.assertRaisesRegex(ValueError, '多条'):
            self.plan(rows=[self.a, dict(self.a,metric=9)])

    def test_add_access_denied_cannot_trigger_delete(self):
        backend = CollisionBackend([self.a])
        with patch.object(backend,'add',side_effect=PermissionError('拒绝访问')):
            result = self.perform(self.plan(), backend)
        self.assertFalse(result['ok'])
        self.assertIn('拒绝访问', result['message'])
        self.assertEqual(backend.rows, [self.a])
        self.assertFalse(backend.calls)

    def test_failed_rebuild_restores_original_metric_and_records_backup(self):
        self.a['metric'] = 7
        for exc in (PermissionError('拒绝访问'), RuntimeError('The object already exists.')):
            backend = CollisionBackend([self.a], retry_error=exc)
            result = self.perform(self.plan(), backend)
            self.assertFalse(result['ok'])
            self.assertEqual(backend.rows, [self.a])
            self.assertEqual(backend.calls.count(('remove', ACTIVE)), 1)
            saved = json.loads(Path(result['backup']).read_text(encoding='utf-8'))
            self.assertEqual(saved['status'], 'rolled_back')
            self.assertEqual(saved['before'], [self.a])

    def test_rollback_failure_is_reported(self):
        backend = CollisionBackend([self.a], retry_error=PermissionError('失败'))
        original = backend.add
        def fail(row):
            if row['store'] == ACTIVE:
                raise PermissionError('恢复被拒绝')
            original(row)
        with patch.object(backend,'add',fail):
            result = self.perform(self.plan(), backend)
        self.assertFalse(result['ok'])
        self.assertIn('自动恢复未完成', result['message'])
        self.assertIn('恢复被拒绝', result['message'])
        self.assertEqual(json.loads(Path(result['backup']).read_text(encoding='utf-8'))['status'], 'rollback_failed')

    def test_restore_to_active_only_reinstates_mirrored_entry_and_drops_consent(self):
        backend = CollisionBackend([self.a])
        result = self.perform(self.plan(), backend)
        plan = routes.restore_plan(result['backup'], backend.rows)
        self.assertFalse(plan['allow_rebuild'])
        self.assertTrue(self.perform(plan, backend)['ok'])
        self.assertEqual(backend.rows, [self.a])

    def test_dual_stack_second_failure_rolls_back_both_preserving_unrelated(self):
        rep = report_fixture()
        rep['net']['routes'] = rep['net']['routes'][::2]
        plan = routes.plan_routes(rep, {}, [], True, allow_rebuild=True)
        original = rep['net']['routes'] + [route('192.0.2.45',idx=19)]
        backend = CollisionBackend(original)
        add = backend.add
        def fail_v6(row):
            if ':' in row['prefix'] and row['store'] == PERSISTENT and not any(
                    x['prefix'] == row['prefix'] for x in backend.rows):
                raise PermissionError('模拟第二个地址失败')
            add(row)
        with patch.object(backend,'add',fail_v6):
            result = self.perform(plan, backend)
        self.assertFalse(result['ok'])
        self.assertIn('第二个地址失败',result['message'])
        self.assertEqual(routes.signatures(backend.rows), routes.signatures(original))

    def test_recheck_dns_and_wlan_before_removing_active(self):
        for changed in ('dns', 'wlan'):
            backend = CollisionBackend([self.a])
            plan = self.plan()
            wlan = plan['wlan']
            addresses = plan['node_guard']['addresses']
            with patch('guard.nodes.resolve', side_effect=[addresses, ['192.0.2.15'] if changed=='dns' else addresses]), \
                 patch('guard.routes.snapshot', return_value={}), \
                 patch('guard.routes.wlan_info', side_effect=[wlan, dict(wlan,gateway='10.0.0.4')]):
                result = self.perform(plan, backend, check_wlan=True)
            self.assertFalse(result['ok'])
            self.assertIn('DNS' if changed == 'dns' else 'WLAN', result['message'])
            self.assertFalse(backend.mutations)

    def test_concurrent_metric_change_is_not_deleted_or_overwritten(self):
        backend = CollisionBackend([self.a])
        def change(row):
            backend.rows[0]['metric'] = 44
            raise RuntimeError('对象已存在。')
        with patch.object(backend,'add',change):
            self.assertFalse(self.perform(self.plan(), backend)['ok'])
        self.assertEqual(backend.rows,[dict(self.a, metric=44)])
        self.assertFalse(backend.mutations)

    def test_failed_final_system_selection_rolls_back(self):
        for wrong in ([], [route(idx=19)], [route(gw='10.0.0.254')]):
            backend = CollisionBackend([self.a])
            plan = self.plan()
            ip = plan['node_guard']['addresses'][0]
            with patch('guard.nodes.resolve', return_value=[ip]), \
                 patch('guard.routes.wlan_info',return_value=plan['wlan']), \
                 patch('guard.routes.snapshot',side_effect=[{}, {},dict(routes=[self.a,self.p],selected={ip:wrong})]):
                result = self.perform(plan, backend, check_wlan=True)
            self.assertFalse(result['ok'])
            self.assertIn('系统未选中',result['message'])
            self.assertEqual(backend.rows, [self.a])

    def test_native_rebuild_ipv4_ipv6_without_real_commands(self):
        for ipv6 in (True, False):
            for mirror in (True, False):
                rep = report_fixture()
                a = rep['net']['routes'][2 if ipv6 else 0]
                p = dict(a, store=PERSISTENT)
                ip = a['prefix'].split('/')[0]
                rep['addresses'] = [ip]
                rep['net']['routes'] = [a]
                plan = routes.plan_routes(rep, {}, [], True, allow_rebuild=True)
                self.ledger.unlink(missing_ok=True)
                rows, events = [a], []
                def read(*args, **kwargs):
                    events.append('read')
                    return copy.deepcopy(rows)
                def snap(*args, **kwargs):
                    return dict(routes=read(),selected={ip:[a]})
                def run(args, timeout):
                    self.assertEqual(args[2], 'ipv6' if ipv6 else 'ipv4')
                    self.assertEqual(args[5:8], ['prefix='+a['prefix'],'interface=7','nexthop='+a['gateway']])
                    key = args[3]+' '+args[-1]
                    events.append(key)
                    if key == 'delete store=active':
                        self.assertTrue(list((self.root/'backups').glob('*.json')))
                        rows.remove(a)
                    elif key == 'add store=persistent':
                        if a in rows:
                            raise RuntimeError('The object already exists.')
                        rows.append(p)
                        if mirror:
                            rows.append(a)
                    elif key == 'add store=active':
                        rows.append(a)
                    else:
                        self.fail(key)
                with patch('guard.routes.run', run), patch('guard.routes.snapshot',snap), \
                     patch('guard.routes.read_routes',read), patch('guard.nodes.resolve',return_value=[ip]), \
                     patch('guard.routes.wlan_info',return_value=rep['wlan']):
                    result = self.perform(plan, None, check_wlan=True)
                self.assertTrue(result['ok'],result['message'])
                self.assertEqual(events[events.index('delete store=active')+1],'add store=persistent')
                self.assertEqual(events.count('add store=active'),0 if mirror else 1)
                self.assertEqual(events.count('add store=persistent'),2)
                self.assertEqual(routes.signatures(rows),routes.signatures([a,p]))

    def test_duplicate_recheck_must_not_accept_wrong_protocol(self):
        backend = CollisionBackend([self.a])
        def race(row):
            backend.rows.append(dict(row,protocol=2))
            raise RuntimeError('对象已存在。')
        with patch.object(backend,'add',race):
            result = self.perform(self.plan(), backend)
        self.assertFalse(result['ok'])
        self.assertFalse(backend.mutations)
        self.assertEqual(backend.rows[-1]['protocol'],2)

    def test_missing_protocol_never_grants_adoption(self):
        from guard.network import normalize_route
        raw = dict(DestinationPrefix=self.a['prefix'], InterfaceIndex=self.a['index'],
                   NextHop=self.a['gateway'], RouteMetric=1)
        with self.assertRaisesRegex(ValueError, 'NetMgmt'):
            self.plan(rows=[normalize_route(raw,ACTIVE)])

    def test_new_ledger_invalidates_preview_before_native_write(self):
        self.ledger.write_text(json.dumps([self.a]),encoding='utf-8')
        with patch('guard.routes.read_routes',return_value=[self.a]), patch('guard.routes.run') as run:
            with self.assertRaisesRegex(ValueError,'管理范围'):
                self.perform(self.plan(), None)
        run.assert_not_called()
        self.assertFalse((self.root/'backups').exists())

    def test_no_mirror_finishes_each_address_before_removing_the_next(self):
        rep = report_fixture()
        rep['net']['routes'] = rep['net']['routes'][::2]
        plan = routes.plan_routes(rep, {}, [], True, allow_rebuild=True)
        backend = CollisionBackend(rep['net']['routes'], mirror=False)
        result = self.perform(plan, backend)
        self.assertTrue(result['ok'], result['message'])
        self.assertEqual(backend.calls, [('add', PERSISTENT), ('remove', ACTIVE),
                                         ('add', PERSISTENT), ('add', ACTIVE)] * 2)

    def test_duplicate_detection_is_bounded_to_known_errors(self):
        code = RuntimeError('localized')
        code.returncode = 5010
        self.assertTrue(routes.duplicate_error(code))
        self.assertTrue(routes.duplicate_error(RuntimeError('对象已经存在。')))
        self.assertFalse(routes.duplicate_error(PermissionError('The object already exists.')))
        self.assertFalse(routes.duplicate_error(RuntimeError('network unreachable')))
