"""Scoped, previewed route transactions. No writes occur during discovery."""
from __future__ import annotations
from copy import deepcopy
import ipaddress
from pathlib import Path
import time
import uuid
import re
from .common import DATA, save_json, read_json, run, timestamp,stage,check_cancelled
from .network import snapshot, route_key, wlan_info,read_routes


def identity(r):
    return (r['prefix'], int(r['index']), r['gateway'], int(r['metric']))


def signatures(rows):
    # A protocol-only replacement is still an external route change.
    return sorted(route_key(r)+(int(r.get('protocol',3)),) for r in rows)


def validate_route(r):
    n = ipaddress.ip_network(r['prefix'], strict=True)
    g = ipaddress.ip_address(r['gateway'])
    if n.prefixlen != n.max_prefixlen or n.version != g.version or g.is_unspecified or g.is_multicast or n.network_address.is_loopback or n.network_address.is_multicast or n.network_address.is_unspecified:
        raise ValueError('仅允许带真实下一跳的 /32 或 /128 节点路由')
    if not 1 <= int(r['index']) <= 2**32-1 or not 0 <= int(r['metric']) <= 65535:
        raise ValueError('路由接口索引或 metric 不合法')
    if r['store'] not in ('ActiveStore','PersistentStore'):
        raise ValueError('不支持的路由存储')


def endpoint(row):
    """Potential Windows collision, never a grant of permission to delete."""
    return row['prefix'], int(row['index']), row['gateway']


def static_keys(rows):
    return {route_key(r) for r in rows if int(r.get('protocol', 3)) == 3}


def conflict_routes(plan):
    """Existing active entries which may collide with a persistent add."""
    if plan['kind'] != 'apply':
        return []
    adding = {endpoint(r) for r in plan['creates'] if r['store'] == 'PersistentStore'}
    return [r for r in plan['before'] if r['store'] == 'ActiveStore' and endpoint(r) in adding]


def rebuildable(plan):
    owned = static_keys(plan['managed_before'])
    return [r for r in conflict_routes(plan) if r.get('protocol', 3) == 3
            and (plan['adopt'] or route_key(r) in owned)]


def needs_rebuild_consent(plan):
    # A metric replacement can remove the active entry even without an add error.
    replaced = {endpoint(r) for r in plan['deletes']}
    return any(endpoint(r) in replaced for r in conflict_routes(plan))


def plan_routes(report, config, managed, adopt=False, cleanup=False, *, allow_rebuild=False):
    if not report['node'] or not report['addresses']:
        raise ValueError('需要先识别并解析当前节点')
    wlan = report['wlan']
    if not wlan['connected'] or not wlan['index']:
        raise ValueError('WLAN 未连接，无法准备变更')
    desired = []
    for ip in report['addresses']:
        v6 = ':' in ip
        gw = config.get('gateway6' if v6 else 'gateway') or wlan['gateway6' if v6 else 'gateway']
        if not gw:
            raise ValueError(f'{ip} 缺少 WLAN {"IPv6" if v6 else "IPv4"} 网关；不能只修复部分地址后视为全部成功')
        for store in ('ActiveStore','PersistentStore'):
            r = dict(prefix=f'{ip}/{128 if v6 else 32}',index=wlan['index'],alias=config.get('wlan',wlan['alias']),gateway=gw,metric=1,ifmetric=0,store=store)
            validate_route(r)
            desired.append(r)
    prefixes = {r['prefix'] for r in desired}
    owned = static_keys(managed)
    if cleanup:
        prefixes.update(r['prefix'] for r in managed)
    before = [r for r in report['net']['routes'] if r['prefix'] in prefixes]
    wanted = static_keys(desired)
    targets = {r['prefix'] for r in desired}
    removable = [r for r in before if r.get('protocol', 3) == 3
                 and (route_key(r) in owned or (adopt and r['prefix'] in targets))]
    # Preserve every unmanaged entry. Adoption is explicit and visible in preview.
    after = [r for r in before if r not in removable]
    for d in desired:
        same = next((r for r in before if route_key(r)==route_key(d)), None)
        if not any(route_key(x)==route_key(d) for x in after):
            after.append(same or d)
    for d in desired:
        if any(r['prefix']==d['prefix'] and r['index']==d['index'] and r['gateway']==d['gateway'] and r['store']==d['store'] and r['metric']!=d['metric'] for r in after):
            raise ValueError('已有相同目标、网卡、下一跳但 metric 不同的路由。请核对后勾选接管，再选择冲突处理方式。')
    before_keys = {route_key(r) for r in before}
    after_keys = {route_key(r) for r in after}
    creates = [r for r in after if route_key(r) not in before_keys]
    deletes = [r for r in before if route_key(r) not in after_keys]
    claimable = wanted if adopt else wanted & (owned | static_keys(creates))
    claims = [r for r in after if r.get('protocol', 3) == 3 and route_key(r) in claimable]
    # Deleting a persistent entry can also delete its active counterpart.
    removing = {endpoint(r) for r in deletes if r['store'] == 'PersistentStore'}
    for r in before:
        if r['store'] == 'ActiveStore' and endpoint(r) in removing and r not in removable:
            raise ValueError('删除持久路由可能影响未接管或受保护的活动路由，已停止。请先核对管理范围。')
    keep_owned = [r for r in managed if r['prefix'] not in prefixes]
    plan = dict(version=1,kind='apply',id=uuid.uuid4().hex,created=time.time(),time=timestamp(),
                wlan=wlan,alias=config.get('wlan',wlan['alias']),before=before,after=after,creates=creates,deletes=deletes,
                managed_before=managed,managed_after=keep_owned+claims,adopt=adopt,cleanup=cleanup,
                node_guard=dict(runtime=config.get('runtime'),manual=config.get('manual',False),node=report['node'],addresses=report['addresses']))
    plan['selected_routes'] = {r['prefix']: r for r in desired if r['store'] == 'ActiveStore'}
    candidates = conflict_routes(plan)
    if len({endpoint(r) for r in candidates}) != len(candidates):
        raise ValueError('发现同一网卡和下一跳存在多条活动记录，无法安全区分，请先核对。')
    if any(r.get('protocol', 3) != 3 for r in candidates):
        raise ValueError('目标活动路由不是 NetMgmt 静态路由，不能接管或重建。')
    plan['allow_rebuild'] = bool(allow_rebuild and rebuildable(plan))
    return plan


def preview_text(plan, *, rebuild_pending=False):
    lines = ['修改范围：仅以下节点主机路由；不修改默认路由、接口优先级或 DNS。',
             f'WLAN 当前接口索引：{plan.get("wlan",{}).get("index", "恢复任务")}',
             '接管现有路由：'+('是（仅本预览所列目标）' if plan.get('adopt') else '否'), '']
    candidates = conflict_routes(plan)
    if candidates:
        eligible = static_keys(rebuildable(plan))
        lines.append('已有活动路由，优先保留并补写持久记录。')
        for r in candidates:
            if route_key(r) not in eligible:
                action = '未接管，冲突时保留'
            elif rebuild_pending:
                action = '下一步选择冲突处理方式'
            elif plan['allow_rebuild']:
                action = '本次允许冲突时重建'
            else:
                action = '冲突时停止，不删除活动路由'
            lines.append(f'  {r["prefix"]}  网卡 #{r["index"]}  下一跳 {r["gateway"]}  metric={r["metric"]}  {action}')
        if needs_rebuild_consent(plan) and not plan['allow_rebuild']:
            lines.append('替换 metric 需要重建授权。请在冲突处理弹窗中选择“允许冲突时重建”后再应用。')
        if plan['allow_rebuild']:
            lines.append('重建会先移除已授权的冲突活动记录，再立即写入持久路由。期间可能断线或改走系统默认路由。')
        lines.append('')
    for verb, key in [('移除旧记录','deletes'),('写入新记录','creates')]:
        for r in plan[key]:
            lines.append(f'{verb}  {r["prefix"]}  网卡 {r.get("alias", "")} (#{r["index"]})  网关 {r["gateway"]}  metric={r["metric"]}  持久化={"是" if r["store"]=="PersistentStore" else "否"}')
    if plan['kind'] == 'apply' and plan['adopt']:
        first_claims = static_keys(plan['managed_after']) - static_keys(plan['managed_before'])
        for row in plan['before']:
            if route_key(row) in first_claims:
                lines.append('接管并保留  ' + str(route_key(row)))
    if not plan['creates'] and not plan['deletes']:
        lines.append('无需写入路由。确认后将核验现有记录，管理范围有变化时才会保存。')
    lines.extend(['', '变更前 → 变更后（包含保留的其他路由）：'])
    for r in plan['before']:
        lines.append('旧  '+str(route_key(r)))
    for r in plan['after']:
        lines.append('新  '+str(route_key(r)))
    lines.extend(['', '执行前会重新读取 WLAN 和两个路由存储；预览已过期或状态变化将拒绝执行。',
                  '备份在任何修改前写入；失败后尽可能恢复，恢复失败会保留详细结果。'])
    return '\n'.join(lines)


class RebuildRequired(RuntimeError):
    """The direct write failed and the user has not authorized a replacement."""


def duplicate_error(exc):
    """Recognize duplicate-object errors only. Unknown errors never authorize removal."""
    if isinstance(exc, PermissionError):
        return False
    if isinstance(exc, FileExistsError) or getattr(exc, 'winerror', None) in (183, 5010) or getattr(exc, 'returncode', None) in (183, 5010):
        return True
    return bool(re.search(
        r'对象(?:已|已经)存在|物件已(?:經)?存在|该文件已存在|当文件已存在时|'
        r'\b(?:object|file) already exists\b|\bERROR_OBJECT_ALREADY_EXISTS\b',
        str(exc), re.IGNORECASE))


class WindowsRoutes:
    def __init__(self, prefixes=None):
        self.prefixes = prefixes

    def read(self):
        return read_routes(self.prefixes)

    @staticmethod
    def _command(verb, row):
        validate_route(row)
        if int(row.get('protocol', 3)) != 3:
            raise ValueError('拒绝写入非 NetMgmt 静态路由')
        family = 'ipv6' if ':' in row['gateway'] else 'ipv4'
        store = 'persistent' if row['store'] == 'PersistentStore' else 'active'
        args = ['netsh.exe', 'interface', family, verb, 'route', f'prefix={row["prefix"]}',
                f'interface={int(row["index"])}', f'nexthop={row["gateway"]}']
        if verb == 'add':
            args.append(f'metric={int(row["metric"])}')
        return args + [f'store={store}']

    def add(self, r):
        args = self._command('add', r)
        matches = [x for x in self.read() if route_key(x) == route_key(r)]
        if matches:
            if signatures(matches) != signatures([r]):
                raise ValueError('路由协议或数量已改变，拒绝写入')
            return
        run(args, 20)

    def remove(self, r):
        # netsh delete does not take a metric. Never delete an ambiguous match.
        matches = [x for x in self.read() if endpoint(x) == endpoint(r) and x['store'] == r['store']]
        if signatures(matches) != signatures([r]) or r.get('protocol', 3) != 3:
            raise ValueError('路由或协议已变化，拒绝删除')
        run(self._command('delete', r), 20)

    def rebuild_active(self, active, persistent):
        # Called immediately after a fresh guarded snapshot. Prepare both commands
        # first and avoid a PowerShell startup while the host route is absent.
        remove = self._command('delete', active)
        add = self._command('add', persistent)
        run(remove, 20)
        run(add, 20)


def _check_transition(before, after, row, adding, allowed):
    """Only the requested write and its possible ActiveStore mirror may change."""
    expected = before + [row] if adding else [x for x in before if route_key(x) != route_key(row)]
    if signatures(after) == signatures(expected):
        return
    if row['store'] == 'PersistentStore':
        active = dict(row, store='ActiveStore')
        previous = [x for x in before if x['store'] == 'ActiveStore' and endpoint(x) == endpoint(row)]
        if all(route_key(x) in allowed for x in previous) and (not adding or route_key(active) in allowed):
            mirrored = [x for x in expected if x not in previous]
            if adding:
                mirrored.append(active)
            if signatures(after) == signatures(mirrored):
                return
    raise RuntimeError('ActiveStore/PersistentStore 核验不一致，可能存在并发变更')


def reconcile(backend, expected, target, allowed, *, rebuild=(), pre_rebuild=None,
              journal=None, rollback=False):
    """Persistent first, with exact per-store authority and bounded conflict recovery."""
    prefixes = {r['prefix'] for r in expected + target}
    target_keys = {route_key(r) for r in target}
    touched = journal if journal is not None else set()

    def read():
        return [r for r in backend.read() if r['prefix'] in prefixes]

    def record(row, state):
        touched.add(route_key(row))
        if row['store'] == 'PersistentStore':
            # A persistent write can mirror to the active store. Do not grant
            # rollback authority over an unrelated pre-existing active entry.
            mirror = route_key(dict(row, store='ActiveStore'))
            if mirror in allowed:
                touched.add(mirror)
            for item in state:
                if item['store'] == 'ActiveStore' and endpoint(item) == endpoint(row) and route_key(item) in allowed:
                    touched.add(route_key(item))

    def add(row, state):
        record(row, state)
        try:
            backend.add(row)
        except (RuntimeError, OSError) as exc:
            if not duplicate_error(exc):
                raise
            fresh = read()
            if route_key(row) in static_keys(fresh):
                # Some commands report a duplicate after persisting successfully.
                _check_transition(state, fresh, row, True, allowed)
                return fresh
            if rollback or row['store'] != 'PersistentStore' or signatures(fresh) != signatures(state):
                raise
            candidates = [a for a in fresh if a['store'] == 'ActiveStore' and endpoint(a) == endpoint(row)]
            if len(candidates) != 1 or any(x['store'] == 'PersistentStore' and endpoint(x) == endpoint(row) for x in fresh):
                raise
            active = candidates[0]
            if route_key(active) not in rebuild or active.get('protocol', 3) != 3 or not pre_rebuild:
                raise RebuildRequired(
                    f'{active["prefix"]} 的活动路由已存在，持久路由仍缺失。已保留原活动路由。'
                    '请核对接管范围，在冲突处理弹窗中选择“允许冲突时重建”后重试。') from exc
            # Recheck the entire preview scope, WLAN, gateway and node before the
            # only operation that may temporarily remove a matching active route.
            pre_rebuild(fresh)
            touched.add(route_key(active))
            try:
                if isinstance(backend, WindowsRoutes):
                    backend.rebuild_active(active, row)
                else:
                    backend.remove(active)
                    backend.add(row)
            except (RuntimeError, OSError) as retry:
                if not duplicate_error(retry):
                    raise
                fresh = read()
                if route_key(row) not in static_keys(fresh):
                    raise
            else:
                fresh = read()
            _check_transition([x for x in state if x != active], fresh, row, True, allowed)
            # Finish this address before starting another persistent operation.
            replacement = dict(row, store='ActiveStore')
            key = route_key(replacement)
            if key not in static_keys(fresh):
                if key not in target_keys or key not in allowed:
                    raise RuntimeError('没有授权补写该活动路由')
                return add(replacement, fresh)
            return fresh
        fresh = read()
        _check_transition(state, fresh, row, True, allowed)
        return fresh

    current = read()
    if not rollback and signatures(current) != signatures(expected):
        if any(r.get('protocol', 3) != 3 and route_key(r) not in target_keys for r in current):
            raise RuntimeError('发现非 NetMgmt 路由，拒绝删除')
        raise RuntimeError('路由核验不一致，操作前出现并发变化')
    for store in ('PersistentStore', 'ActiveStore'):
        for r in list(current):
            if r['store'] != store or route_key(r) in target_keys:
                continue
            if r.get('protocol', 3) != 3:
                raise RuntimeError('发现非 NetMgmt 路由，拒绝删除')
            if route_key(r) not in allowed:
                raise RuntimeError('发现未经授权或并发改变的路由，拒绝删除')
            if store == 'PersistentStore' and any(
                x['store'] == 'ActiveStore' and endpoint(x) == endpoint(r)
                and (route_key(x) not in allowed or x.get('protocol', 3) != 3) for x in current
            ):
                raise RuntimeError('持久路由删除可能影响未授权的活动路由，已停止')
            record(r, current)
            backend.remove(r)
            fresh = read()
            _check_transition(current, fresh, r, False, allowed)
            current = fresh
        for r in target:
            if r['store'] == store and route_key(r) not in {route_key(x) for x in current}:
                if route_key(r) not in allowed:
                    raise RuntimeError('发现未经授权的路由变化，拒绝补写')
                current = add(r, current)
    if signatures(read()) != signatures(target):
        raise RuntimeError('ActiveStore/PersistentStore 核验不一致；不会显示修复成功')


def verify_selection(plan):
    addresses = plan['node_guard']['addresses']
    net = snapshot(addresses=addresses)
    if wlan_info(net, plan['alias']) != plan['wlan']:
        raise RuntimeError('修复期间 WLAN 状态或网关已变化')
    prefixes = {r['prefix'] for r in plan['before'] + plan['after']}
    if signatures([r for r in net['routes'] if r['prefix'] in prefixes]) != signatures(plan['after']):
        raise RuntimeError('核对选路时路由记录已发生变化')
    for ip in addresses:
        prefix = f"{ip}/{128 if ':' in ip else 32}"
        chosen = net['selected'].get(ip, [])
        expected = plan['selected_routes'][prefix]
        if not chosen or any(route_key(r) != route_key(expected) for r in chosen):
            raise RuntimeError(f'系统未选中预览中的 WLAN 节点路由：{ip}')


def execute(plan, backend=None, backup_dir=None, check_wlan=True, ledger_path=None,*,stop=None,progress=None):
    if not isinstance(plan.get('id'),str) or not re.fullmatch(r'[0-9a-f]{32}',plan['id']):
        raise ValueError('路由计划编号无效')
    native=backend is None
    ledger_path = Path(ledger_path or DATA/'managed.json')

    def check_ledger():
        if native and plan['kind'] == 'apply' and (read_json(ledger_path, []) or []) != plan['managed_before']:
            raise ValueError('路由管理范围在预览后发生变化，请重新检查')
    for r in plan['before']+plan['after']:
        validate_route(r)
    if any(r.get('protocol',3)!=3 for r in plan['creates']+plan['deletes']):
        raise ValueError('拒绝修改非 NetMgmt 静态路由')
    if not 0 <= time.time()-plan['created'] < 180:
        raise ValueError('变更预览已超过 3 分钟，请重新检查')
    prefixes = {r['prefix'] for r in plan['before']+plan['after']}
    backend = backend if backend is not None else WindowsRoutes(prefixes)
    noop=not plan['creates'] and not plan['deletes']
    if noop and signatures(plan['before'])!=signatures(plan['after']):raise ValueError('路由计划差异不一致')
    def checked_snapshot(stop=None):
        if not check_wlan or plan['kind'] != 'apply':
            return None
        from .nodes import read_nodes, resolve
        guard=plan.get('node_guard',{})
        if guard.get('runtime'):
            if not guard['manual']:
                try:
                    nodes,_=stage('重新确认运行节点',lambda:read_nodes(guard['runtime']),stop,progress)
                except (OSError, ValueError, TypeError):
                    raise ValueError('无法重新核对运行节点，请检查配置来源或重新检测') from None
                selected=next((n.to_dict() for n in nodes if n.tag==guard['node']['tag']),None)
                if selected!=guard['node']:
                    raise ValueError('运行节点配置在预览后变化，请重新检查')
        if guard.get('node') and sorted(stage('重新确认节点 A / AAAA 地址',lambda:resolve(guard['node']['host'],stop),stop,progress))!=sorted(guard['addresses']):
            raise ValueError('节点 DNS 地址在预览后变化，请重新检查')
        net=stage('核对 WLAN、网关及两个路由存储',lambda:snapshot(stop),stop,progress)
        current = wlan_info(net, plan['alias'])
        if current != plan['wlan']:
            raise ValueError('WLAN 状态或网关已变化，请重新检查并生成预览')
        return net

    def pre_rebuild(state):
        if progress:
            progress('重建前再次核对节点、WLAN 和路由')
        latest = checked_snapshot()
        check_ledger()
        rows = latest['routes'] if native and latest is not None else backend.read()
        if signatures([r for r in rows if r['prefix'] in prefixes]) != signatures(state):
            raise ValueError('重建前路由发生变化，已停止')
        if not 0 <= time.time() - plan['created'] < 180:
            raise ValueError('重建前预览已过期，请重新检查')

    net = checked_snapshot(stop)
    current = [r for r in (net['routes'] if native and net is not None else stage('核对路由是否发生并发变化',backend.read,stop,progress)) if r['prefix'] in prefixes]
    if signatures(current)!=signatures(plan['before']):
        raise ValueError('路由自预览后已变化，已停止；请重新检查')
    check_cancelled(stop)
    if not 0 <= time.time()-plan['created'] < 180:raise ValueError('变更预览已超过 3 分钟，请重新检查')
    check_ledger()
    ledger_changed=plan['managed_before']!=plan['managed_after']
    if noop and not ledger_changed:
        return dict(ok=True,message='核验通过；ActiveStore / PersistentStore 与预览一致，未修改路由，无需更新管理记录。',backup='',route_changed=False)
    allowed = static_keys(plan['creates'] + plan['deletes'])
    rebuild = static_keys(rebuildable(plan)) if plan.get('allow_rebuild') is True else set()
    if needs_rebuild_consent(plan) and not rebuild:
        raise ValueError('替换现有路由的 metric 需要在冲突处理弹窗中授权重建')
    if plan['kind'] == 'apply':
        owned = static_keys(plan['managed_before'])
        current_targets = {f"{ip}/{128 if ':' in ip else 32}" for ip in plan['node_guard']['addresses']}
        for r in plan['deletes']:
            if route_key(r) not in owned and not (plan['adopt'] and r['prefix'] in current_targets):
                raise ValueError('本次未授权删除该路由')
    elif plan['kind'] == 'restore':
        # A confirmed restore may need to recreate an owned active entry when
        # reverting an earlier persistent add. Never inherit the rebuild option.
        allowed.update(static_keys(plan['managed_before']) & static_keys(plan['before']))
    else:
        raise ValueError('路由操作类型无效')
    allowed.update(rebuild)
    journal = set()
    path = Path(backup_dir or DATA/'backups') / f'{time.strftime("%Y%m%d-%H%M%S")}-{plan["id"]}.json'
    backup = deepcopy(plan)
    backup.update(status='prepared', backup_time=timestamp())
    if progress:progress('备份变更前记录')
    save_json(path, backup)  # Failure to write the backup aborts before mutation.
    ledger_saved = False
    try:
        # Cancellation ends at the transaction boundary. Never interrupt writes/rollback.
        if not noop:
            stage('应用差异并核验两个路由存储',
                  lambda: reconcile(backend, plan['before'], plan['after'], allowed,
                                    rebuild=rebuild, pre_rebuild=pre_rebuild, journal=journal),
                  progress=progress)
            if check_wlan and plan['kind'] == 'apply':
                stage('核对节点系统选路及 WLAN 网关', lambda: verify_selection(plan), progress=progress)
        elif progress:progress('保存已确认的管理范围')
        check_ledger()
        save_json(ledger_path, plan['managed_after'])
        ledger_saved = True
        backup.update(status='committed',completed=timestamp())
        save_json(path, backup)
        message = '核验通过；未修改路由，已保存管理范围。' if noop else '路由配置已符合预期，活动路由和持久路由均已核验通过。'
        if not noop and check_wlan and plan['kind'] == 'apply':
            message += '已确认系统对节点地址的选路经过指定 WLAN。'
        return dict(ok=True, message=message, backup=str(path), route_changed=not noop)
    except Exception as e:
        rollback_error = ''
        try:
            if progress:progress('操作失败，正在恢复本次变更')
            if not noop:
                reconcile(backend, plan['after'], plan['before'], journal, rollback=True)
            if ledger_saved and read_json(ledger_path) == plan['managed_after']:
                save_json(ledger_path, plan['managed_before'])
        except Exception as rollback_exception:
            rollback_error = str(rollback_exception)
        backup.update(status='rollback_failed' if rollback_error else 'rolled_back',
                      error=str(e),rollback_error=rollback_error,completed=timestamp())
        save_json(path, backup)
        heading = '持久化未完成' if isinstance(e, RebuildRequired) else '修改失败'
        detail = f'自动恢复未完成：{rollback_error}' if rollback_error else '本次变更已恢复至备份状态'
        return dict(ok=False, message=f'{heading}：{e}\n{detail}', backup=str(path), route_changed=not noop)


def restore_plan(path, current):
    b = read_json(path)
    if not b or b.get('version')!=1 or b.get('status') not in ('committed','rollback_failed','prepared'):
        raise ValueError('请选择本工具的有效备份；已自动恢复的备份无需重复恢复')
    prefixes = {r['prefix'] for r in b['before']+b['after']}
    now = [r for r in current if r['prefix'] in prefixes]
    if signatures(now)!=signatures(b['after']):
        raise ValueError('当前路由与备份的操作后状态不一致（可能有外部修改）。为避免覆盖，已拒绝自动恢复；可根据备份人工核对。')
    p = deepcopy(b)
    p.update(kind='restore',allow_rebuild=False,adopt=False,id=uuid.uuid4().hex,created=time.time(),time=timestamp(),
             before=now,after=b['before'],managed_before=b['managed_after'],managed_after=b['managed_before'])
    p['creates']=[r for r in p['after'] if route_key(r) not in {route_key(x) for x in now}]
    p['deletes']=[r for r in now if route_key(r) not in {route_key(x) for x in p['after']}]
    return p
