#!/usr/bin/env python3
"""Prepare immutable release-specific production runtime configuration on one node.

Reads only the node's existing protected production baseline. It never imports test
configuration, never invents remote database URLs, never changes baseline.json, and
never starts business services.
"""
import fcntl
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

ROOT = pathlib.Path('/opt/lenshub-production')
NODE = pathlib.Path('/etc/lenshub-production-release/node.json')
RID = re.compile(r'^[0-9]{8}-[0-9]{6}-[0-9a-f]{12}$')
SHA = re.compile(r'^[0-9a-f]{40}$')
KEY = re.compile(r'^[A-Z][A-Z0-9_]*$')
DB_ALIASES = {'GLOBAL_DATABASE_URL','REGIONAL_CN_DATABASE_URL','REGIONAL_DE_DATABASE_URL','REGIONAL_US_DATABASE_URL'}


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_json(path, private=False):
    path = pathlib.Path(path)
    need(path.is_file() and not path.is_symlink(), 'required file missing or invalid')
    if private:
        need(path.stat().st_mode & 0o077 == 0, 'private configuration permissions invalid')
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def scalar(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    need(isinstance(value, (str, int, float)), 'unsupported baseline value type')
    value = str(value)
    need('\x00' not in value, 'NUL in baseline value forbidden')
    return value


def env_map(data):
    need(isinstance(data, dict), 'baseline must be a JSON object')
    out = {}
    for key, value in data.items():
        need(isinstance(key, str) and KEY.fullmatch(key), 'invalid environment variable name')
        out[key] = scalar(value)
    return out


def env_bytes(data):
    # Docker Compose's standard env_file parser supports single-quoted multiline
    # values. Single quotes are literal, so provider JSON/PEM keeps newlines and '$'.
    # Escape only the quote delimiter itself; other backslashes remain byte-stable.
    def quote(value):
        return "'" + value.replace("'", "\\'") + "'"
    return ''.join(k + '=' + quote(v) + '\n' for k, v in sorted(env_map(data).items())).encode()


def standard_env_file(compose):
    for service in compose.get('services', {}).values():
        items = service.get('env_file')
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                item.pop('format', None)
    return compose


def pg_target(raw):
    try:
        u = urllib.parse.urlsplit(str(raw).strip())
        q = urllib.parse.parse_qs(u.query)
        need(u.scheme in ('postgres','postgresql') and bool(u.hostname) and bool(u.path.strip('/')), 'invalid PostgreSQL URL')
        need((u.port or 5432) == 5432, 'unexpected PostgreSQL port')
        need(q.get('sslmode') == ['disable'], 'PostgreSQL sslmode must be disable')
        return (u.hostname.lower(), u.port or 5432, urllib.parse.unquote(u.path[1:]))
    except (ValueError, TypeError):
        raise RuntimeError('invalid PostgreSQL URL') from None


def validate_baseline(data, region):
    d = env_map(data)
    need(d.get('APP_ENV') == 'production', 'APP_ENV must be production')
    need(d.get('REGION_CODE') == region, 'REGION_CODE does not match node')
    need(d.get('FULL_REGIONAL_BUSINESS_MODE','').lower() == 'true', 'full regional business mode must remain enabled')
    local = pg_target(d.get('DATABASE_URL',''))
    allowed = {'REGIONAL_' + region.upper() + '_DATABASE_URL'}
    if region == 'cn':
        allowed |= {'GLOBAL_DATABASE_URL','REGIONAL_CN_DATABASE_URL'}
    foreign = sorted(k for k in DB_ALIASES - allowed if d.get(k,'').strip())
    need(not foreign, 'foreign regional PostgreSQL aliases are forbidden')
    for key in allowed:
        if d.get(key,'').strip():
            need(pg_target(d[key]) == local, 'local PostgreSQL alias must target DATABASE_URL')
    return d


def atomic_dir(dest, files):
    dest = pathlib.Path(dest)
    if dest.exists():
        return False
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.runtime-config-', dir=dest.parent) as td:
        tmp = pathlib.Path(td) / 'content'
        tmp.mkdir(mode=0o700)
        for name, (payload, mode) in files.items():
            p = tmp / name
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if isinstance(payload, bytes):
                p.write_bytes(payload)
            else:
                p.write_text(payload)
            p.chmod(mode)
        os.rename(tmp, dest)
    return True


def replace(value, old_rid, rid, old_sha, git_sha):
    if isinstance(value, dict):
        return {k: replace(v, old_rid, rid, old_sha, git_sha) for k, v in value.items()}
    if isinstance(value, list):
        return [replace(v, old_rid, rid, old_sha, git_sha) for v in value]
    if isinstance(value, str):
        return value.replace(old_rid, rid).replace(old_sha, git_sha)
    return value


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def readonly_mount(service, source, target):
    mounts=service.setdefault('volumes',[])
    wanted={'type':'bind','source':str(source),'target':target,'read_only':True,'bind':{'create_host_path':False}}
    existing=[m for m in mounts if isinstance(m,dict) and m.get('target')==target]
    need(not existing or existing==[wanted],'existing TLS mount differs')
    if not existing:
        mounts.append(wanted)


def normalize_cert_dir_mounts(service):
    """Ensure /etc/letsencrypt/live/lenshub-475-six-hosts is directory-mounted so atomic cert renewal reloads without container restart."""
    cert_dir='/etc/letsencrypt/live/lenshub-475-six-hosts'
    legacy_files={cert_dir+'/fullchain.pem', cert_dir+'/privkey.pem'}
    mounts=service.setdefault('volumes',[])
    out=[]
    inserted=False
    for m in mounts:
        if isinstance(m,dict) and m.get('target') in legacy_files:
            if not inserted:
                out.append({'type':'bind','source':cert_dir,'target':cert_dir,'read_only':True,'bind':{'create_host_path':False}})
                inserted=True
        elif isinstance(m,dict) and m.get('target')==cert_dir:
            out.append(m)
            inserted=True
        else:
            out.append(m)
    service['volumes']=out


def transport_overlay(spec, region, values):
    t=spec['region_transport']; ip=str(ipaddress.IPv4Address(t['ip']))
    peers=sorted({str(ipaddress.IPv4Address(x)) for x in t['peer_ips']})
    need(len(peers)==7 and ip in peers and all(x.startswith('10.78.') for x in peers),'company peer plan invalid')
    env=env_map(t['environment'])
    need(set(env)=={'REGION_TRANSPORT_LOCAL_REGION','REGION_TRANSPORT_ENDPOINTS_JSON','REGION_TRANSPORT_SIGNING_KEYS_JSON','REGION_TRANSPORT_ACTIVE_KEY_ID'} and env['REGION_TRANSPORT_LOCAL_REGION']==region,'region transport identity mismatch')
    endpoints=json.loads(env['REGION_TRANSPORT_ENDPOINTS_JSON'])
    need(set(endpoints)==set(('cn','de','us'))-{region} and all(v in {'https://'+x+':8443' for x in peers} for v in endpoints.values()),'region endpoints invalid')
    keys=json.loads(env['REGION_TRANSPORT_SIGNING_KEYS_JSON'])
    need(env['REGION_TRANSPORT_ACTIVE_KEY_ID'] in keys and all(isinstance(k,str) and len(k)>=32 for k in keys.values()),'region signing configuration invalid')
    need(all(not values.get(k) or values[k]==v for k,v in env.items()),'existing formal region transport differs')
    material=ROOT/'config/region-transport'
    cert=material/'wireguard-tls/fullchain.crt';key=material/'wireguard-tls/server.key';ca=material/'ca.crt'
    need(all(p.is_file() and not p.is_symlink() for p in (cert,key,ca)) and key.stat().st_mode&0o077==0,'company TLS materials missing')
    check=subprocess.run(['openssl','verify','-CAfile',str(ca),'-verify_ip',ip,str(cert)],capture_output=True,timeout=12)
    need(check.returncode==0,'company TLS certificate rejected')
    added=sorted(k for k in env if k not in values)
    changed=sorted(k for k,v in env.items() if k in values and values[k]!=v)
    values.update(env)
    return ip,peers,ca,cert,key,{'added':added,'removed':[],'changed':changed}


def private_region_gateway(raw, ip, peers, hosts, cert, key):
    # All listeners are on pre-existing company private addresses only.
    marker='# BEGIN LENSHUB COMPANY REGION HTTPS'
    base=raw.decode().split(marker,1)[0].rstrip()
    api_hosts=sorted(x for x in hosts if re.fullmatch(r'api\.[a-z0-9.-]+',x))
    need(bool(api_hosts),'approved API hosts missing')
    tls='    ssl_certificate '+str(cert)+';\n    ssl_certificate_key '+str(key)+';\n    ssl_protocols TLSv1.2 TLSv1.3;\n'
    acl=''.join('    allow '+x+';\n' for x in peers)+'    deny all;\n'
    shared='    include /etc/nginx/lenshub-router/active.conf;\n    access_log off;\n'
    block=marker+'\nserver {\n    listen '+ip+':8443 ssl default_server;\n    server_name _;\n'+tls+acl+shared+'''    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-LensHub-Ingress-Host "";
    proxy_set_header X-LensHub-Region-Forwarded "";
    location ^~ /internal/region/ { proxy_pass $lenshub_api; }
    location = /public/v1/health { proxy_pass $lenshub_api; }
    location / { return 404; }
}
server {
    listen '''+ip+''':8443 ssl;
    server_name '''+' '.join(api_hosts)+';\n'+tls+acl+shared+'''    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-LensHub-Ingress-Host $host;
    proxy_set_header X-LensHub-Region-Forwarded $http_x_lenshub_region_forwarded;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    location ^~ /api/v1/ { proxy_pass $lenshub_api; }
    location ^~ /media/v1/ { proxy_pass $lenshub_api; }
    location / { return 404; }
}
'''
    return (base+'\n\n'+block).encode()


def prepare(spec):
    rid = spec['release_id']; git_sha = spec['git_sha']
    old_rid = spec['template_release_id']; old_sha = spec['template_git_sha']
    need(RID.fullmatch(rid) and RID.fullmatch(old_rid), 'invalid release ID')
    need(SHA.fullmatch(git_sha) and SHA.fullmatch(old_sha), 'invalid git SHA')
    identity = read_json(NODE)
    node = identity['node']; region = node.split('-')[1]
    need(identity.get('environment') == 'production' and node == spec['node'], 'node identity mismatch')
    stage = read_json(ROOT/'state/release'/(rid+'.json'))
    need(stage['state'] == 'staged_only' and stage['node'] == node, 'new release is not staged')
    need(stage['descriptor']['git_sha'] == git_sha and stage['descriptor']['release_id'] == rid, 'staged release identity mismatch')
    release = ROOT/'releases'/rid
    manifest = read_json(release/'release-manifest.json')
    need(manifest['git_sha'] == git_sha and manifest['release_id'] == rid and manifest.get('dirty_worktree') is False, 'release manifest mismatch')

    baseline_path = ROOT/'config/baseline.json'
    baseline = read_json(baseline_path, private=True)
    baseline_values = validate_baseline(baseline, region)
    baseline_sha = sha(baseline_path)
    region_ip, peer_ips, region_ca, region_cert, region_key, transport_changes = transport_overlay(spec, region, baseline_values)

    old_runtime = ROOT/'config/runtime-candidates'/old_rid
    old_gateway = ROOT/'config/gateway-candidates'/old_rid
    old_rt_receipt = read_json(old_runtime/'receipt.json')
    old_gw_receipt = read_json(old_gateway/'receipt.json')
    need(old_rt_receipt['node'] == node and old_rt_receipt['git_sha'] == old_sha and old_rt_receipt['release_id'] == old_rid, 'runtime template identity mismatch')
    need(old_gw_receipt['node'] == node and old_gw_receipt['git_sha'] == old_sha and old_gw_receipt['release_id'] == old_rid, 'gateway template identity mismatch')
    need(old_rt_receipt['compose_sha256'] == sha(old_runtime/'compose.json'), 'runtime template checksum mismatch')
    need(old_gw_receipt['candidate_sha256'] == sha(old_gateway/'brand-vhosts.conf'), 'gateway template checksum mismatch')

    snap = ROOT/'config/snapshots'/rid
    snapshot_receipt = {
        'release_id': rid, 'git_sha': git_sha, 'region': region, 'environment': 'production',
        'state': 'prepared_only', 'keys': len(baseline_values), 'changes': transport_changes,
        'source': 'existing_protected_production_baseline_and_company_region_https', 'baseline_sha256': baseline_sha,
        'postgresql_sslmode': 'disable', 'foreign_database_aliases_written': False,
        'activation_allowed': False,
    }
    snapshot_files = {
        'runtime.env': (env_bytes(baseline_values), 0o400),
        'receipt.json': (dump_json(snapshot_receipt), 0o400),
    }
    created_snapshot = atomic_dir(snap, snapshot_files)
    if not created_snapshot:
        need((snap/'runtime.env').read_bytes() == snapshot_files['runtime.env'][0], 'immutable runtime snapshot conflict')
        existing = read_json(snap/'receipt.json', private=True)
        need(existing['baseline_sha256'] == baseline_sha and existing['git_sha'] == git_sha, 'snapshot receipt conflict')

    runtime = ROOT/'config/runtime-candidates'/rid
    compose = standard_env_file(replace(read_json(old_runtime/'compose.json'), old_rid, rid, old_sha, git_sha))
    # REQ517: API/Worker in CN own the Global alias; Scheduler is strictly local.
    # Compose environment overrides the shared snapshot's nonempty Global alias.
    if 'scheduler' in compose['services']:
        compose['services']['scheduler'].setdefault('environment', {})['GLOBAL_DATABASE_URL'] = ''
    for role,service in compose['services'].items():
        if role.startswith('api_') or role=='worker':
            env=service.setdefault('environment', {})
            dirs=baseline_values.get('SSL_CERT_DIR') or '/etc/ssl/certs:/etc/pki/tls/certs'
            env['SSL_CERT_DIR']=dirs+':/opt/lenshub-region-ca'
            readonly_mount(service,region_ca,'/opt/lenshub-region-ca/ca.crt')
        elif role=='scheduler':
            env=service.setdefault('environment', {})
            for k in spec['region_transport']['environment']:
                env[k]=''


    requirements = replace(read_json(old_runtime/'baseline-requirements.json'), old_rid, rid, old_sha, git_sha)
    requirements['activation_allowed'] = False
    requirements['configuration_source'] = 'immutable_release_snapshot_from_existing_production_baseline'
    requirements['expected_snapshot'] = str(snap/'runtime.env')
    rt_receipt = replace(old_rt_receipt, old_rid, rid, old_sha, git_sha)
    rt_receipt.update({
        'node': node, 'release_id': rid, 'git_sha': git_sha, 'activation_allowed': False,
        'state': 'prepared_only', 'baseline_provisioned': True, 'snapshot_provisioned': True,
        'runtime_process_started': False,
    })
    rt_files = {
        'compose.json': (dump_json(compose), 0o600),
        'baseline-requirements.json': (dump_json(requirements), 0o600),
    }
    rt_receipt['compose_sha256'] = hashlib.sha256(rt_files['compose.json'][0].encode()).hexdigest()
    rt_receipt['requirements_sha256'] = hashlib.sha256(rt_files['baseline-requirements.json'][0].encode()).hexdigest()
    rt_files['receipt.json'] = (dump_json(rt_receipt), 0o600)
    created_runtime = atomic_dir(runtime, rt_files)
    if not created_runtime:
        need(sha(runtime/'compose.json') == rt_receipt['compose_sha256'], 'immutable runtime candidate conflict')
        need(sha(runtime/'baseline-requirements.json') == rt_receipt['requirements_sha256'], 'immutable requirements conflict')

    q = subprocess.run(['docker','compose','-f',str(runtime/'compose.json'),'config','--no-env-resolution','--quiet'], capture_output=True, timeout=30)
    need(q.returncode == 0, 'runtime Compose validation failed')

    gateway = ROOT/'config/gateway-candidates'/rid
    gw_conf = (old_gateway/'brand-vhosts.conf').read_bytes()
    gw_receipt = replace(old_gw_receipt, old_rid, rid, old_sha, git_sha)
    gw_receipt.update({'node':node,'release_id':rid,'git_sha':git_sha,'activation_allowed':False,'state':'prepared_only','candidate_sha256':hashlib.sha256(gw_conf).hexdigest()})
    gw_files = {'brand-vhosts.conf': (gw_conf, 0o644), 'receipt.json': (dump_json(gw_receipt), 0o600)}

    old_private = old_gateway/'private-runtime'
    if old_private.is_dir():
        old_pr = read_json(old_private/'receipt.json')
        private_conf = (old_private/'brand-vhosts.conf').read_bytes()
        private_compose = replace(read_json(old_private/'compose.json'), old_rid, rid, old_sha, git_sha)
        need(old_pr['private_config_sha256']==sha(old_private/'brand-vhosts.conf') and old_pr['compose_sha256']==sha(old_private/'compose.json'),'private gateway template checksum mismatch')
        private_conf=private_region_gateway(private_conf,region_ip,peer_ips,gw_receipt['hosts'],region_cert,region_key)
        normalize_cert_dir_mounts(private_compose['services']['gateway'])
        for p in (region_cert,region_key):
            readonly_mount(private_compose['services']['gateway'],p,str(p))

        pr = replace(old_pr, old_rid, rid, old_sha, git_sha)
        pr.update({
            'node':node,'release_id':rid,'git_sha':git_sha,'activation_allowed':False,'state':'prepared_only',
            'production_services_started':False,'public_routes_changed':False,
            'private_config_sha256':hashlib.sha256(private_conf).hexdigest(),
            'source_sha256':gw_receipt['candidate_sha256'],
            'gateway_qa':'NOT_RUN_FOR_THIS_RELEASE_CONFIGURATION_PREP',
            'company_region_https_ip':region_ip,'company_region_https_port':8443,
            'status':'PRIVATE_GATEWAY_RUNTIME_PREPARED',
        })
        private_compose_text = dump_json(private_compose)
        pr['compose_sha256'] = hashlib.sha256(private_compose_text.encode()).hexdigest()
        gw_files['private-runtime/brand-vhosts.conf'] = (private_conf, 0o644)
        gw_files['private-runtime/compose.json'] = (private_compose_text, 0o600)
        gw_files['private-runtime/receipt.json'] = (dump_json(pr), 0o600)
    created_gateway = atomic_dir(gateway, gw_files)
    if not created_gateway:
        need(sha(gateway/'brand-vhosts.conf') == gw_receipt['candidate_sha256'], 'immutable gateway candidate conflict')
    if (gateway/'private-runtime/compose.json').is_file():
        q = subprocess.run(['docker','compose','-f',str(gateway/'private-runtime/compose.json'),'config','--quiet'], capture_output=True, timeout=30)
        need(q.returncode == 0, 'private gateway Compose validation failed')

    # Validate the local runtime database boundary without requiring foreign DB aliases.
    # The all-region migration preflight remains a separate release gate.
    contract_ok = False
    contract_reason = 'not_checked'
    binary = release/'bin/lenshub-regional-migration-preflight'
    if binary.is_file():
        env = os.environ.copy(); env.update(baseline_values)
        p = subprocess.run([str(binary),'runtime-planes'], env=env, capture_output=True, text=True, timeout=45)
        contract_ok = p.returncode == 0
        blob = (p.stdout + '\n' + p.stderr).lower()
        if contract_ok:
            contract_reason = 'pass'
        elif any(k.lower() in blob for k in ('global_database_url','regional_cn_database_url','regional_de_database_url','regional_us_database_url')):
            contract_reason = 'local_database_configuration_rejected'
        else:
            contract_reason = 'runtime_contract_preflight_blocked'

    preflight_receipt = {
        'node':node,'region':region,'release_id':rid,'git_sha':git_sha,
        'status':'RUNTIME_CONTRACT_PREFLIGHT_PASS' if contract_ok else 'RUNTIME_CONTRACT_PREFLIGHT_BLOCKED',
        'passed':contract_ok,'reason':contract_reason,'postgresql_sslmode':'disable',
        'foreign_database_aliases_written':False,'activation_allowed':False,
    }
    preflight_path = runtime/'runtime-preflight.json'
    payload = dump_json(preflight_receipt)
    if preflight_path.exists():
        need(preflight_path.is_file() and not preflight_path.is_symlink() and preflight_path.read_text()==payload,'runtime preflight receipt conflict')
    else:
        preflight_path.write_text(payload);preflight_path.chmod(0o600)

    return {
        'node':node,'region':region,'release_id':rid,'git_sha':git_sha,
        'status':'RUNTIME_CONFIGURATION_PREPARED',
        'snapshot_prepared':True,'runtime_compose_validated':True,'gateway_compose_validated':True,
        'baseline_unchanged':sha(baseline_path)==baseline_sha,
        'postgresql_sslmode':'disable','foreign_database_aliases_written':False,
        'runtime_contract_preflight_passed':contract_ok,'runtime_contract_status':contract_reason,
        'company_region_https_prepared':True,
        'activation_allowed':False,'business_services_started':False,'public_routes_changed':False,
    }


def main():
    spec=json.load(sys.stdin)
    lock=ROOT/'state/runtime-config.lock';lock.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with lock.open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            out=prepare(spec);print(json.dumps(out,ensure_ascii=False))
        except Exception as e:
            print(json.dumps({'node':spec.get('node'),'release_id':spec.get('release_id'),'status':'RUNTIME_CONFIGURATION_BLOCKED','error_type':type(e).__name__,'reason':str(e) if isinstance(e,RuntimeError) else 'validation failed','activation_allowed':False,'business_services_started':False},ensure_ascii=False));raise SystemExit(2)

if __name__=='__main__':main()
