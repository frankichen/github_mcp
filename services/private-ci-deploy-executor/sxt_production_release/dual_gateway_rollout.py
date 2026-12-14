#!/usr/bin/env python3
"""Read all seven actual dual-gateway plans, then roll only an authorized exact release.
The node script runs over the existing fixed SSH inventory; no remote installation
is needed for inventory or planning. Unknown outcomes require reconciliation.
"""
import argparse
import concurrent.futures
import fcntl
import json
import pathlib
import shlex
import subprocess
import sys
import datetime as dt

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
sys.path.insert(0,str(CODE))
import prepare_release_runtime as prr
NODE_SCRIPT=pathlib.Path(__file__).resolve().parent/'dual_gateway_node.py'
ORDER=('zs-de-2','zs-us-2','zs-de-3','zs-us-3','zs-de-1','zs-us-1','zs-cn-1')


def need(ok,msg):
    if not ok: raise RuntimeError(msg)


def node_call(node,action,rid=None,sha=None,fingerprint=None):
    args=['python3','-B','-',action,node]
    if rid:args+=['--release-id',rid,'--expected-sha',sha]
    if fingerprint:args+=['--fingerprint',fingerprint]
    p=subprocess.run(prr.ssh_base(node)+[shlex.join(args)],input=NODE_SCRIPT.read_bytes(),capture_output=True,timeout=420 if action=='apply' else 120)
    try:d=json.loads(p.stdout)
    except (ValueError,TypeError):raise RuntimeError('node_response_unavailable:'+node) from None
    need(p.returncode==0,'node_blocked:'+node+':'+str(d.get('reason','unknown')))
    need(d.get('node')==node,'node_identity_mismatch:'+node)
    return d


def all_nodes(action,rid=None,sha=None):
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        data=dict(zip(ORDER,ex.map(lambda n:node_call(n,action,rid,sha),ORDER)))
    need(set(data)==set(ORDER),'seven_node_inventory_incomplete');return data


def baseline(states):
    pairs={(x['active_release_id'],x['active_git_sha']) for x in states.values()}
    need(len(pairs)==1,'mixed_active_releases_require_reconciliation')
    need(all(x.get('architecture')=='dual_gateway' and x.get('public_health') is True and x.get('private_health') is True and x.get('leader_jobs')==n.endswith('-1') for n,x in states.items()),'actual_dual_gateway_or_leader_health_mismatch')
    return next(iter(pairs))


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['inventory','plan','apply']);p.add_argument('--release-id');p.add_argument('--expected-sha');a=p.parse_args()
    if a.action=='inventory':
        data=all_nodes('inventory');rid,sha=baseline(data);return {'status':'SEVEN_NODE_DUAL_GATEWAY_INVENTORY_VERIFIED','active_release_id':rid,'active_git_sha':sha,'nodes':data}
    need(a.release_id and a.expected_sha,'exact release identity required')
    with (BASE/'.dual-gateway-release.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        plans=all_nodes('plan',a.release_id,a.expected_sha)
        prior=baseline({n:p['current'] for n,p in plans.items()})
        need(all(p.get('release_id')==a.release_id and p.get('git_sha')==a.expected_sha and p.get('candidate_integrity_verified') is True for p in plans.values()),'target plan identity mismatch')
        allowed=all(p.get('gate_allowed') is True and all(v is True for v in p['gate_checks'].values()) for p in plans.values())
        result={'status':'PLAN_VERIFIED','architecture':'dual_gateway','release_id':a.release_id,'git_sha':a.expected_sha,'prior_release_id':prior[0],'prior_git_sha':prior[1],'node_order':list(ORDER),'activation_allowed':allowed,'all_nodes_plan_verified':True,'nodes':plans,'completed':[]}
        if a.action=='plan':return result
        need(allowed,'all seven existing release gates must authorize exact release before execution')
        # Journal local progress after each success. Never retry a node after unknown SSH outcome.
        receipts=BASE/'production-release-receipts';receipts.mkdir(mode=0o700,exist_ok=True);journal=receipts/(a.release_id+'.dual-gateway-progress.json')
        need(not journal.exists(),'previous rollout journal exists; reconcile instead of restarting')
        def save():
            tmp=journal.with_suffix('.pending');tmp.write_text(json.dumps(result,indent=2,sort_keys=True)+'\n');tmp.chmod(0o600);tmp.replace(journal)
        result['status']='ROLLOUT_IN_PROGRESS';save()
        for n in ORDER:
            print('EXECUTING',n,file=sys.stderr,flush=True)
            result['executing_node']=n;save()
            try:r=node_call(n,'apply',a.release_id,a.expected_sha,plans[n]['current']['fingerprint'])
            except Exception:
                result['status']='RECONCILIATION_REQUIRED';save();raise
            need(r.get('status')=='RELEASE_VERIFIED' and r.get('git_sha')==a.expected_sha and r.get('release_id')==a.release_id,'node execution receipt mismatch:'+n)
            result['completed'].append(n);result['nodes'][n]['execution']=r;save();print('VERIFIED',n,file=sys.stderr,flush=True)
        final=all_nodes('inventory');need(baseline(final)==(a.release_id,a.expected_sha),'seven-node final runtime SHA mismatch')
        result['status']='SEVEN_NODE_RELEASE_VERIFIED';result['final_inventory']=final;result['executing_node']=None;result['recorded_at_beijing']=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S');save();return result

if __name__=='__main__':
    try:print(json.dumps(main(),sort_keys=True))
    except Exception as e:print(json.dumps({'status':'BLOCKED_OR_RECONCILIATION_REQUIRED','reason':str(e) if isinstance(e,RuntimeError) else type(e).__name__}));sys.exit(2)
