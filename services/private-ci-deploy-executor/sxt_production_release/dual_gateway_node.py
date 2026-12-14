#!/usr/bin/env python3
"""Seven-node production release: discover the actual shared dual-gateway route.
No initial provisioning, gateway recreation, database writes or completed-release rollback.
The existing release_gate.py remains mandatory for an activation.
"""
import argparse
import fcntl
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path('/opt/lenshub-production')
LIB = pathlib.Path('/usr/local/lib/lenshub-production-release')
IDENTITY = pathlib.Path('/etc/lenshub-production-release/node.json')
PROJECT = 'lenshub-production'
GATEWAYS = (PROJECT + '-public-gateway', PROJECT + '-private-gateway')
PORTS = {'blue': (28081, 28083), 'green': (28082, 28084)}
NODES = ('zs-cn-1', 'zs-de-1', 'zs-de-2', 'zs-de-3', 'zs-us-1', 'zs-us-2', 'zs-us-3')
RID = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{12}\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def read(p):
    return json.loads(p.read_text())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run(args, timeout=30):
    p = subprocess.run(args, capture_output=True, timeout=timeout)
    need(p.returncode == 0, 'command_failed:' + str(args[0]))
    return p.stdout


def inspect(name, optional=False):
    p = subprocess.run(['docker', 'inspect', name], capture_output=True, timeout=20)
    if optional and p.returncode:
        return None
    need(p.returncode == 0, 'container_unavailable:' + name)
    data = json.loads(p.stdout)
    need(len(data) == 1, 'container_identity_mismatch:' + name)
    return data[0]


def running(d):
    return d is not None and d['State']['Running'] and not d['State']['Restarting'] and d['State'].get('Health', {}).get('Status', 'healthy') == 'healthy'


def one_mount(d, destination):
    mounts = [m for m in d.get('Mounts', []) if m['Destination'] == destination]
    need(len(mounts) == 1 and mounts[0]['Type'] == 'bind' and not mounts[0]['RW'], 'read_only_mount_required:' + destination)
    return pathlib.Path(mounts[0]['Source'])


def route_bytes(slot):
    a, w = PORTS[slot]
    return (f'set $lenshub_api http://127.0.0.1:{a};\nset $lenshub_web http://127.0.0.1:{w};\nset $lenshub_slot {slot};\n').encode()


def parse_route(data):
    # Match the three variables and their paired ports, not just a label.
    normalized = b'\n'.join(line.strip() for line in data.splitlines() if line.strip()) + b'\n'
    for slot in PORTS:
        if normalized == route_bytes(slot):
            return slot
    raise RuntimeError('unsupported_or_inconsistent_active_route')


def atomic_write(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(prefix='.release-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp, mode); os.replace(tmp, path)
        d = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(d)
        finally: os.close(d)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def wait_until(fn, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn(): return True
        time.sleep(.5)
    return False


def wait_stable(fn, timeout=35):
    deadline=time.monotonic()+timeout; count=0
    while time.monotonic()<deadline:
        count=count+1 if fn() else 0
        if count>=3:return True
        time.sleep(.5)
    return False


def nginx_workers(gw):
    data = run(['docker', 'top', gw, '-eo', 'pid,ppid,args'], 15).decode()
    return {line.split()[0] for line in data.splitlines()[1:] if 'nginx: worker process' in line and 'shutting down' not in line}


def reload_both():
    previous = {g: nginx_workers(g) for g in GATEWAYS}
    need(all(previous.values()), 'gateway_workers_missing')
    for g in GATEWAYS:
        run(['docker', 'exec', g, 'nginx', '-s', 'reload'], 20)
    # A reload signal alone does not establish that the private gateway loaded the new config.
    def new_generation():
        current={g:nginx_workers(g) for g in GATEWAYS}
        return all(current[g] and current[g].isdisjoint(previous[g]) for g in GATEWAYS)
    need(wait_until(new_generation, 25), 'gateway_worker_generation_not_reloaded')


def test_both():
    for g in GATEWAYS:
        run(['docker', 'exec', g, 'nginx', '-t'], 20)


def switch_pair(path, old, target, test_configs, reload_configs, verify, wait=wait_stable):
    need(path.read_bytes() == old, 'route_changed_before_switch')
    old_slot = parse_route(old)
    need(target != old_slot, 'target_is_active')
    mode = stat.S_IMODE(path.stat().st_mode)
    atomic_write(path, route_bytes(target), mode)
    try:
        test_configs()
    except Exception:
        # No running gateway changed yet. Restore the uncommitted file.
        atomic_write(path, old, mode)
        raise
    try:
        reload_configs()
        need(wait(lambda: verify(target), 35), 'dual_gateway_post_switch_health_failed')
    except Exception as first:
        # Compensate only an incomplete route switch, never a completed release.
        atomic_write(path, old, mode)
        try:
            test_configs(); reload_configs()
            need(wait(lambda: verify(old_slot), 35), 'old_route_health_not_restored')
        except Exception as restore:
            raise RuntimeError('INCOMPLETE_SWITCH_RECONCILIATION_REQUIRED') from restore
        raise RuntimeError('INCOMPLETE_SWITCH_RESTORED') from first


def health(body):
    try:
        d = json.loads(body); data = d.get('data', {})
        return d.get('code') == 'success' and data.get('status') == 'ok' and all(data.get('checks', {}).get(k) == 'ok' for k in ('api', 'postgres', 'redis', 'rabbitmq'))
    except (ValueError, TypeError, AttributeError):
        return False


def curl(url, extra=(), slot=None, web=False):
    try:
        out = run(['curl', '--noproxy', '*', '--silent', '--show-error', '--fail', '--max-time', '6', '--include', *extra, url], 10)
        headers, body = out.split(b'\r\n\r\n', 1)
        if slot is not None and not any(l.strip().lower() == b'x-lenshub-release-slot: ' + slot.encode() for l in headers.splitlines()):
            return False
        return body.strip() == b'ok' if web else health(body)
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False


def gateway_health(hosts, private_ip, slot):
    return all(curl('https://' + host + '/public/v1/health', ('--resolve', host + ':443:127.0.0.1'), slot=slot) for host in hosts) and curl('https://' + private_ip + ':8443/public/v1/health', ('--cacert', str(ROOT/'config/region-transport/ca.crt')))


def live_router():
    dirs = []; fingerprint = {}
    for g in GATEWAYS:
        d = inspect(g)
        need(running(d) and d['HostConfig']['NetworkMode'] == 'host', 'gateway_not_running:' + g)
        p = one_mount(d, '/etc/nginx/lenshub-router')
        need(p.is_dir() and not p.is_symlink() and p.resolve() == p and p.is_relative_to(ROOT), 'gateway_router_path_invalid')
        dirs.append(p)
        config = one_mount(d, '/etc/nginx/conf.d/default.conf')
        need(config.is_file() and config.is_relative_to(ROOT), 'gateway_config_mount_invalid')
        text = run(['docker', 'exec', g, 'nginx', '-T'], 20)
        need(b'include /etc/nginx/lenshub-router/active.conf;' in text, 'gateway_active_route_not_included')
        parts=config.relative_to(ROOT/'config').parts
        need(len(parts)>=3 and parts[0] in ('gateway-candidates','runtime-candidates') and RID.fullmatch(parts[1]),'gateway_template_mount_identity_invalid')
        fingerprint[g] = {'id': d['Id'], 'config_sha256': digest(config.read_bytes()), 'effective_config_sha256': digest(text), 'gateway_template_release_id':parts[1]}
    need(dirs[0] == dirs[1], 'public_private_router_mounts_differ')
    path = dirs[0]/'active.conf'
    need(path.is_file() and not path.is_symlink() and path.stat().st_uid == 0, 'active_route_missing_or_unsafe')
    return path, fingerprint


def mounted_release(service, destination, web=False):
    d = inspect(PROJECT + '-' + service + '-1')
    need(running(d), 'active_service_not_healthy:' + service)
    p = one_mount(d, destination)
    if web:
        need(p.parts[-2:] == ('frontend', 'html'), 'web_mount_not_release_frontend'); p = p.parent.parent
    need(p.parent == ROOT/'releases' and RID.fullmatch(p.name) and not p.is_symlink(), 'service_release_mount_invalid:' + service)
    m = read(p/'release-manifest.json')
    need(m['release_id'] == p.name and SHA.fullmatch(m['git_sha']) and p.name.endswith(m['git_sha'][:12]) and m['dirty_worktree'] is False, 'active_release_manifest_invalid:' + service)
    return p.name, m['git_sha']


def mounted_gateway_receipts(node,public_rid,private_rid):
    public=ROOT/'config/gateway-candidates'/public_rid; private=ROOT/'config/gateway-candidates'/private_rid/'private-runtime'
    g=read(public/'receipt.json');pr=read(private/'receipt.json')
    for r,rid in ((g,public_rid),(pr,private_rid)):
        need(r.get('node')==node and r.get('release_id')==rid and SHA.fullmatch(r.get('git_sha','')) and rid.endswith(r['git_sha'][:12]),'mounted_gateway_receipt_identity_mismatch')
    need(g['candidate_sha256']==digest((public/'brand-vhosts.conf').read_bytes()) and pr['private_config_sha256']==digest((private/'brand-vhosts.conf').read_bytes()) and pr.get('company_region_https_port')==8443,'mounted_gateway_source_checksum_or_port_mismatch')
    return g,pr


def rebind(value,old_rid,new_rid,old_sha,new_sha):
    if isinstance(value,str):return value.replace(old_rid,new_rid).replace(old_sha,new_sha)
    if isinstance(value,list):return [rebind(x,old_rid,new_rid,old_sha,new_sha) for x in value]
    if isinstance(value,dict):return {k:rebind(v,old_rid,new_rid,old_sha,new_sha) for k,v in value.items()}
    return value


def equivalent_template(node,current):
    # Active binary release and long-lived gateway template have independent lifecycles.
    # An externally prepared backend may lack a runtime receipt. Do NOT manufacture
    # one: only reuse a previously verified template proven structurally identical.
    rid=current['active_release_id'];sha=current['active_git_sha'];slot=current['active_slot'];rt=ROOT/'config/runtime-candidates'/rid;compose=rt/'compose.json'
    need(compose.is_file() and not compose.is_symlink(),'active_compose_missing')
    roles=['api_'+slot,'web_'+slot]+(['worker','scheduler'] if current['leader_jobs'] else [])
    for role in roles:
        d=inspect(PROJECT+'-'+role+'-1');labels=d['Config'].get('Labels',{});need(labels.get('com.docker.compose.project')==PROJECT and labels.get('com.docker.compose.project.config_files')==str(compose),'active_compose_label_mismatch:'+role)
    run(['docker','compose','-f',str(compose),'config','--no-env-resolution','--quiet'],30)
    live=read(compose);snap=ROOT/'config/snapshots'/rid;sr=read(snap/'receipt.json');baseline=ROOT/'config/baseline.json'
    need(sr.get('release_id')==rid and sr.get('region')==node.split('-')[1] and sr.get('environment')=='production' and sr.get('postgresql_sslmode')=='disable' and sr.get('foreign_database_aliases_written') is False and sr.get('baseline_sha256')==digest(baseline.read_bytes()),'active_snapshot_baseline_provenance_mismatch')
    need((snap/'runtime.env').is_file() and not (snap/'runtime.env').is_symlink() and (snap/'runtime.env').stat().st_mode & 0o077==0,'active_snapshot_permissions_invalid')
    # Check live baseline values are actually present; never expose or copy credentials.
    sys.path.insert(0,str(LIB));import runtime_config_node as rc
    values=rc.validate_baseline(read(baseline),node.split('-')[1]);raw=(snap/'runtime.env').read_bytes()
    need(all(rc.env_bytes({k:v}) in raw for k,v in values.items()),'active_snapshot_baseline_values_differ')
    for candidate in sorted((ROOT/'config/runtime-candidates').glob('*'),reverse=True):
        if not RID.fullmatch(candidate.name):continue
        try:
            tr=read(candidate/'receipt.json');crid=candidate.name;csha=tr['git_sha'];gp=ROOT/'config/gateway-candidates'/crid;g=read(gp/'receipt.json');pr=read(gp/'private-runtime/receipt.json')
            if not (SHA.fullmatch(csha) and crid.endswith(csha[:12]) and all(x.get('node')==node and x.get('release_id')==crid and x.get('git_sha')==csha and x.get('state')=='prepared_only' for x in (tr,g,pr))):continue
            if tr['compose_sha256']!=digest((candidate/'compose.json').read_bytes()) or tr['requirements_sha256']!=digest((candidate/'baseline-requirements.json').read_bytes()):continue
            if g['candidate_sha256']!=digest((gp/'brand-vhosts.conf').read_bytes()) or pr['private_config_sha256']!=digest((gp/'private-runtime/brand-vhosts.conf').read_bytes()) or pr['compose_sha256']!=digest((gp/'private-runtime/compose.json').read_bytes()):continue
            if g['candidate_sha256']!=current['gateway_public_source_sha256'] or pr['private_config_sha256']!=current['gateway_private_source_sha256']:continue
            if rebind(read(candidate/'compose.json'),crid,rid,csha,sha)!=live:continue
            return {'node':node,'architecture':'dual_gateway','active_release_id':rid,'active_git_sha':sha,'template_release_id':crid,'template_git_sha':csha,'template_equivalence_verified':True,'active_compose_sha256':digest(compose.read_bytes()),'snapshot_source_sha_matches_active':sr.get('git_sha')==sha}
        except (OSError,ValueError,KeyError,TypeError):continue
    raise RuntimeError('no_verified_equivalent_live_runtime_template')


def inventory(node):
    ident = read(IDENTITY)
    need(ident.get('environment') == 'production' and ident.get('node') == node and node in NODES, 'node_identity_mismatch')
    path, gw = live_router(); old = path.read_bytes(); slot = parse_route(old)
    rid, sha = mounted_release('api_' + slot, '/opt/lenshub')
    need(mounted_release('web_' + slot, '/usr/share/nginx/html', True) == (rid, sha), 'active_api_web_versions_differ')
    if node.endswith('-1'):
        for role in ('worker', 'scheduler'):
            need(mounted_release(role, '/opt/lenshub') == (rid, sha), 'active_jobs_version_mismatch:' + role)
    else:
        for role in ('worker', 'scheduler'):
            need(not running(inspect(PROJECT+'-'+role+'-1', optional=True)), 'unexpected_nonleader_jobs:' + role)
    public_rid=gw[GATEWAYS[0]]['gateway_template_release_id'];private_rid=gw[GATEWAYS[1]]['gateway_template_release_id']
    g,pr=mounted_gateway_receipts(node,public_rid,private_rid)
    hosts = sorted(h for h in g['hosts'] if h.startswith('api.')); ip = pr['company_region_https_ip']
    need(hosts and gateway_health(hosts, ip, slot), 'current_public_or_private_health_failed')
    result = {'node': node, 'architecture': 'dual_gateway', 'active_slot': slot, 'active_release_id': rid, 'active_git_sha': sha, 'route_path': str(path), 'route_sha256': digest(old), 'gateways': gw, 'gateway_public_source_sha256':g['candidate_sha256'], 'gateway_private_source_sha256':pr['private_config_sha256'], 'hosts': hosts, 'private_ip': ip, 'public_health': True, 'private_health': True, 'leader_jobs': node.endswith('-1')}
    result['fingerprint'] = digest(json.dumps(result, sort_keys=True).encode())
    return result


def gate(rid):
    return json.loads(run(['python3', '-B', str(LIB/'release_gate.py'), '--release-id', rid], 30))


def plan(node, rid, sha):
    current = inventory(node)
    need(not (ROOT/'state/dual-gateway-pending.json').exists() and not (ROOT/'state/rollout-pending.json').exists(), 'unresolved_rollout_requires_reconciliation')
    need(current['active_release_id'] != rid, 'target_already_active_use_inventory')
    release = ROOT/'releases'/rid
    rec = read(ROOT/'state/release'/(rid+'.json')); m = read(release/'release-manifest.json')
    need(rec.get('node') == node and rec.get('state') == 'staged_only' and m.get('git_sha') == sha and m.get('release_id') == rid, 'target_release_identity_mismatch')
    sys.path.insert(0, str(LIB))
    from stage import verify_tree, descriptor
    verify_tree(release, descriptor(rec['descriptor']))
    staged_checksums_sha256 = digest((release/'checksums.sha256').read_bytes())
    staged_manifest_sha256 = digest((release/'release-manifest.json').read_bytes())
    rt = ROOT/'config/runtime-candidates'/rid; r = read(rt/'receipt.json')
    need(r.get('node') == node and r.get('git_sha') == sha and r.get('release_id') == rid and digest((rt/'compose.json').read_bytes()) == r.get('compose_sha256'), 'candidate_compose_receipt_mismatch')
    g = read(ROOT/'config/gateway-candidates'/rid/'receipt.json'); p = read(ROOT/'config/gateway-candidates'/rid/'private-runtime/receipt.json')
    need(all(x.get('node') == node and x.get('release_id') == rid and x.get('git_sha') == sha for x in (g,p)), 'target_gateway_identity_mismatch')
    need(sorted(h for h in g['hosts'] if h.startswith('api.')) == current['hosts'] and p.get('company_region_https_ip') == current['private_ip'] and p.get('company_region_https_port') == 8443, 'gateway_topology_changed_requires_review')
    verdict = gate(rid)
    need(verdict.get('node') == node and verdict.get('release_id') == rid and verdict.get('git_sha') == sha, 'release_gate_identity_mismatch')
    if verdict['activation_allowed']:
        ep = ROOT/'state/release-evidence'/(rid+'.json'); ev = read(ep)
        need(ep.stat().st_uid == 0 and not ep.is_symlink() and ep.stat().st_mode & 0o077 == 0 and ev.get('git_sha') == sha and ev.get('release_id') == rid and ev.get('private_ci_job_id') and ev.get('private_ci_attestation_id') and ev.get('test_deployment_id') and ev.get('controller_proof_sha256') and ev.get('database_receipt_sha256'), 'exact_controller_release_evidence_required')
    return {'node': node, 'release_id': rid, 'git_sha': sha, 'current': current, 'target_slot': 'green' if current['active_slot']=='blue' else 'blue', 'gate_checks': verdict['checks'], 'gate_allowed': verdict['activation_allowed'] is True, 'candidate_integrity_verified': True, 'staged_checksums_sha256': staged_checksums_sha256, 'staged_manifest_sha256': staged_manifest_sha256}


def apply(node, rid, sha, fingerprint):
    lock = ROOT/'state/rollout.lock'; pending = ROOT/'state/dual-gateway-pending.json'
    with lock.open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = plan(node, rid, sha); c = p['current']; slot = p['target_slot']
        need(c['fingerprint'] == fingerprint, 'LIVE_STATE_DRIFT_STOP')
        need(p['gate_allowed'] and all(v is True for v in p['gate_checks'].values()), 'RELEASE_GATE_BLOCKED')
        path = pathlib.Path(c['route_path']); old = path.read_bytes(); need(digest(old)==c['route_sha256'], 'ROUTE_CHANGED_STOP')
        compose = ['docker','compose','-p',PROJECT,'-f',str(ROOT/'config/runtime-candidates'/rid/'compose.json')]
        state = {'node':node,'release_id':rid,'git_sha':sha,'previous_release_id':c['active_release_id'],'previous_git_sha':c['active_git_sha'],'from_slot':c['active_slot'],'to_slot':slot,'phase':'prewarm'}
        atomic_write(pending, (json.dumps(state)+'\n').encode())
        run(compose+['up','-d','--no-deps','--no-build','--pull','never','api_'+slot,'web_'+slot],120)
        a,w = PORTS[slot]
        def candidate():
            try:
                return mounted_release('api_'+slot,'/opt/lenshub')==(rid,sha) and mounted_release('web_'+slot,'/usr/share/nginx/html',True)==(rid,sha) and curl(f'http://127.0.0.1:{a}/public/v1/health',('-H','Host: '+c['hosts'][0])) and curl(f'http://127.0.0.1:{w}/nginx-health',web=True)
            except (RuntimeError, OSError): return False
        need(wait_until(candidate,75), 'standby_candidate_health_failed')
        need(inventory(node)['fingerprint']==fingerprint, 'active_state_changed_during_prewarm')
        state['phase']='switch'; atomic_write(pending,(json.dumps(state)+'\n').encode())
        switch_pair(path,old,slot,test_both,reload_both,lambda s:gateway_health(c['hosts'],c['private_ip'],s))
        state['phase']='jobs'; atomic_write(pending,(json.dumps(state)+'\n').encode())
        if c['leader_jobs']:
            run(['docker','stop','--time','30',PROJECT+'-worker-1',PROJECT+'-scheduler-1'],75)
            run(compose+['up','-d','--no-deps','--no-build','--pull','never','worker','scheduler'],120)
            def jobs():
                try: return all(mounted_release(role,'/opt/lenshub')==(rid,sha) for role in ('worker','scheduler'))
                except (RuntimeError,OSError): return False
            need(wait_until(jobs,60),'leader_jobs_not_healthy')
        final=inventory(node)
        need(final['active_slot']==slot and final['active_release_id']==rid and final['active_git_sha']==sha,'FINAL_RUNTIME_IDENTITY_MISMATCH')
        result={**state,'status':'RELEASE_VERIFIED','current':final}
        receipt=ROOT/'state/release-evidence'/(rid+'.dual-gateway-runtime.json')
        atomic_write(receipt,(json.dumps(result,sort_keys=True)+'\n').encode()); pending.unlink()
        return result


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('action',choices=['inventory','template','plan','apply']); p.add_argument('node',choices=NODES); p.add_argument('--release-id'); p.add_argument('--expected-sha'); p.add_argument('--fingerprint'); a=p.parse_args()
    if a.action=='inventory': return inventory(a.node)
    if a.action=='template': return equivalent_template(a.node,inventory(a.node))
    need(RID.fullmatch(a.release_id or '') and SHA.fullmatch(a.expected_sha or '') and a.release_id.endswith(a.expected_sha[:12]),'exact_release_identity_required')
    if a.action=='plan': return plan(a.node,a.release_id,a.expected_sha)
    need(re.fullmatch(r'[0-9a-f]{64}',a.fingerprint or ''),'plan_fingerprint_required')
    return apply(a.node,a.release_id,a.expected_sha,a.fingerprint)


if __name__=='__main__':
    try: print(json.dumps(main(),sort_keys=True))
    except Exception as e:
        print(json.dumps({'status':'BLOCKED_OR_RECONCILIATION_REQUIRED','reason':str(e) if isinstance(e,RuntimeError) else type(e).__name__})); sys.exit(2)
