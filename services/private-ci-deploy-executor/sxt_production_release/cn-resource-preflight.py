#!/usr/bin/env python3
"""CN node-local resource preflight. No credential output, authentication, SQL, messages or activation."""
import concurrent.futures
import datetime
import ipaddress
import json
import pathlib
import re
import socket
import stat
import subprocess
import time

ROOT = pathlib.Path('/opt/lenshub-production')
TARGETS = {
    'postgresql': ('pgm-bp10w35t7102fs95.pg.rds.aliyuncs.com', (5432,), ('user','password','database')),
    'redis': ('r-bp10pgyicffhavpemy.redis.rds.aliyuncs.com', (6379,), ('db','tls','password')),
    'rabbitmq': ('rabbitmq-cn-b2r52pdtb01-cn-hangzhou-vpc.mq.amqp.aliyuncs.com', (5672,5671), ('user','password','vhost','tls')),
}
LABELS = {'地址':'host','端口':'port','帐号':'user','账号':'user','密码':'password','数据库':'database','虚拟主机':'vhost','TLS':'tls'}
PRIVATE = tuple(ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))


def secure(p, directory=False):
    try:
        s = p.lstat()
        return s.st_uid == s.st_gid == 0 and stat.S_IMODE(s.st_mode) == (0o700 if directory else 0o600) and (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode))
    except OSError:
        return False


def config_shape(p, name):
    host, ports, required = TARGETS[name]
    result = {'configuration_file': str(p), 'private_file': secure(p)}
    if not result['private_file']:
        result['configuration'] = 'BLOCKED_FILE'
        return result, None
    # Retain only public connection coordinates and presence flags; never return credential values.
    fields, present = {}, {}
    try:
        if p.stat().st_size > 16384:
            raise ValueError('size')
        for line in p.read_text(encoding='utf-8-sig').splitlines():
            if not line.strip():
                continue
            m = re.fullmatch(r'\s*([^:=：]+)\s*[:=：]\s*(.*?)\s*',line)
            if not m or m.group(1).strip() not in LABELS:
                raise ValueError('format')
            key = LABELS[m.group(1).strip()]
            if name == 'redis' and key == 'database':
                key = 'db'
            if key in present:
                raise ValueError('duplicate')
            present[key] = bool(m.group(2))
            if key in ('host','port','tls','db'):
                fields[key] = m.group(2)
        port = int(fields.get('port','0'))
        if fields.get('host') != host or port not in ports or not all(present.get(k) for k in required):
            raise ValueError('target or required field')
        if name != 'postgresql' and fields.get('tls','').lower() not in ('true','false'):
            raise ValueError('TLS')
        if name == 'redis' and not fields.get('db','').isdigit():
            raise ValueError('database')
        if name == 'rabbitmq' and (fields['tls'].lower() == 'true') != (port == 5671):
            raise ValueError('AMQP port/TLS mismatch')
    except (OSError,ValueError,UnicodeError):
        result['configuration'] = 'BLOCKED_FORMAT_OR_TARGET'
        return result, None
    result.update(configuration='PASS', host=host, port=port, tls=fields.get('tls','unverified').lower())
    return result, (host,port)


def network(target):
    host, port = target
    try:
        addresses=sorted({x[4][0] for x in socket.getaddrinfo(host,port,socket.AF_INET,socket.SOCK_STREAM)})
    except OSError:
        return {'dns':'FAILED','tcp':'NOT_RUN'}
    if not addresses or len(addresses)>8 or not all(any(ipaddress.ip_address(a) in n for n in PRIVATE) for a in addresses):
        return {'dns':'BLOCKED_NON_PRIVATE_OR_UNEXPECTED','tcp':'NOT_RUN'}
    def probe(a):
        t=time.monotonic()
        try:
            with socket.create_connection((a,port),timeout=4):
                return {'ip':a,'status':'PASS','ms':round((time.monotonic()-t)*1000,2)}
        except OSError:
            return {'ip':a,'status':'FAILED'}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        rows=list(pool.map(probe,addresses))
    return {'dns':'PASS','tcp':'PASS' if all(r['status']=='PASS' for r in rows) else 'BLOCKED','addresses':rows}


def check_resource(name):
    r,target=config_shape(ROOT/'config/resources'/(name+'.credentials'),name)
    if target:
        r.update(network(target))
    else:
        r.update(dns='NOT_RUN',tcp='NOT_RUN')
    r['authentication']='NOT_EXECUTED_BY_PREFLIGHT'
    return r


def main():
    state_path=ROOT/'state/cn-node-preparation.json'
    result={'node':'zs-cn-1','environment':'production','checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'scope':'staging_only','activation_enabled':False,'resources':{}}
    if not all(secure(p,True) for p in (ROOT,ROOT/'config',ROOT/'config/resources',ROOT/'state')) or not secure(state_path):
        result['status']='BLOCKED_LOCAL_RESOURCE_DIRECTORY'
        print(json.dumps(result));return
    try:
        state=json.loads(state_path.read_text())
        if state['node']!='zs-cn-1' or state['environment']!='production':raise ValueError('identity')
    except (OSError,ValueError,KeyError,TypeError):
        result['status']='BLOCKED_NODE_IDENTITY';print(json.dumps(result));return
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        result['resources']=dict(zip(TARGETS,pool.map(check_resource,TARGETS)))
    result['baseline_present']=secure(ROOT/'config/baseline.json')
    result['dns_recovery_timer_active']=subprocess.run(['systemctl','is-active','--quiet','lenshub-aliyun-dns-replies.timer'],timeout=3).returncode==0
    result['status']='NETWORK_READY_AUTH_AND_RELEASE_GATES_PENDING' if all(r['configuration']=='PASS' and r['tcp']=='PASS' for r in result['resources'].values()) else 'BLOCKED_RESOURCE_CONFIGURATION_OR_NETWORK'
    print(json.dumps(result,sort_keys=True))

if __name__=='__main__':
    main()
