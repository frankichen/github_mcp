#!/usr/bin/env python3
"""One-node forward-only production database release operation.

Uses only the node's local production database connection. No cross-region DB access,
no Goose down, no schema cleanup, no test-data import.
"""
import hashlib,json,os,pathlib,re,shutil,subprocess,sys,urllib.parse,configparser
os.umask(0o077)
ROOT=pathlib.Path('/opt/lenshub-production')
NODE=pathlib.Path('/etc/lenshub-production-release/node.json')


def need(ok,msg):
    if not ok: raise RuntimeError(msg)

def sha_bytes(value): return hashlib.sha256(value).hexdigest()
def sha_file(path):
    h=hashlib.sha256()
    with pathlib.Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''): h.update(b)
    return h.hexdigest()

def run(cmd,env,sql=None,timeout=60):
    p=subprocess.run(cmd,input=sql,capture_output=True,text=True,env=env,timeout=timeout)
    if p.returncode:
        err=p.stderr.lower();reason=next((x for x in ('no password supplied','permission denied','authentication failed','server version mismatch','connection refused','timeout','duplicate key','already exists','does not exist','syntax error','violates') if x in err),'other')
        raise RuntimeError(pathlib.Path(cmd[0]).name+' failed: '+reason)
    return p.stdout if pathlib.Path(cmd[0]).name=='psql' else p.stdout+'\n'+p.stderr


def connection(region,baseline):
    u=urllib.parse.urlsplit(str(baseline['DATABASE_URL']))
    q=urllib.parse.parse_qs(u.query)
    need(u.scheme in ('postgres','postgresql') and u.path=='/lenshub_prod' and q.get('sslmode')==['disable'],'DATABASE_URL must be local lenshub_prod with sslmode=disable')
    env=os.environ.copy();env['PGSSLMODE']='disable';env['PGCONNECT_TIMEOUT']='12';args=[];goose_dsn=str(baseline['DATABASE_URL'])
    if region=='cn':
        env.update(PGHOST=u.hostname,PGPORT=str(u.port or 5432),PGDATABASE='lenshub_prod',PGUSER=urllib.parse.unquote(u.username or ''),PGPASSWORD=urllib.parse.unquote(u.password or ''))
        env.pop('PGSERVICE',None);client=ROOT/'tools/postgresql-18'
        receipt=json.loads((ROOT/'tools/postgresql-18.receipt.json').read_text())
        need(receipt['status']=='PG18_RELEASE_CLIENT_READY','CN PostgreSQL 18 release client unavailable')
        for name,digest in receipt['sha256'].items():need(sha_file(client/name)==digest,'CN PostgreSQL client checksum mismatch')
    else:
        p=pathlib.Path(os.environ.get('PGSERVICEFILE',str(pathlib.Path.home()/'.pg_service.conf')));c=configparser.ConfigParser(interpolation=None);c.read(p);a=c['lenshub-rds-admin']
        need(a['host']==u.hostname and a.get('port','5432')==str(u.port or 5432) and a['sslmode']=='disable','regional admin service target mismatch')
        args=['--dbname=service=lenshub-rds-admin dbname=lenshub_prod sslmode=disable'];goose_dsn='service=lenshub-rds-admin dbname=lenshub_prod sslmode=disable';client=pathlib.Path('/usr/lib/postgresql/18/bin')
    return env,args,goose_dsn,client


def main():
    spec=json.load(sys.stdin);action=spec['action'];rid=spec['release_id'];git_sha=spec['git_sha']
    identity=json.loads(NODE.read_text());node=identity['node'];region=node.split('-')[1]
    need(node==spec['node'] and identity['environment']=='production','node identity mismatch')
    stage=json.loads((ROOT/'state/release'/(rid+'.json')).read_text());need(stage['state']=='staged_only' and stage['node']==node and stage['descriptor']['git_sha']==git_sha,'release is not staged on this node')
    release=ROOT/'releases'/rid;manifest=json.loads((release/'release-manifest.json').read_text());need(manifest['git_sha']==git_sha and manifest['release_id']==rid,'release manifest mismatch')
    migrations=release/'db/migrations';goose=release/'bin/goose';need(migrations.is_dir() and goose.is_file(),'release migration tooling missing')
    versions=sorted({int(p.name.split('_')[0]) for p in migrations.glob('*.sql')});need(versions,'release has no migrations');target=max(versions)
    baseline_path=ROOT/'config/baseline.json';need(baseline_path.is_file() and not baseline_path.is_symlink() and baseline_path.stat().st_mode&0o077==0,'protected baseline unavailable');baseline=json.loads(baseline_path.read_text());need(baseline.get('REGION_CODE')==region,'baseline region mismatch')
    baseline_sha=sha_file(baseline_path);env,args,goose_dsn,client=connection(region,baseline);psql=['psql','-X','-w','-qAt','-v','ON_ERROR_STOP=1',*args]
    def facts():
        sql="""BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT jsonb_build_object('database',current_database(),'ssl_disabled',COALESCE((SELECT NOT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()),false),'version',(SELECT max(version_id) FROM goose_db_version WHERE is_applied),'history',(SELECT jsonb_agg(version_id ORDER BY version_id) FROM (SELECT DISTINCT ON (version_id) version_id,is_applied FROM goose_db_version ORDER BY version_id,id DESC) h WHERE is_applied),'identity',(SELECT system_identifier::text FROM pg_control_system()),'size',pg_database_size(current_database()),'users',(SELECT count(*) FROM user_account),'owners',(SELECT count(*) FROM device_owner),'orders',(SELECT count(*) FROM storage_order),'business_schema',to_regclass('public.user_account') IS NOT NULL AND to_regclass('public.device_info') IS NOT NULL AND to_regclass('public.product_profile') IS NOT NULL); COMMIT;"""
        x=json.loads(run(psql,env,sql));need(x['database']=='lenshub_prod' and x['ssl_disabled'] and x['business_schema'],'local database readiness failed');x['physical_identity_digest']=sha_bytes(x.pop('identity').encode());return x
    current=facts();history=set(current['history'])-{0};release_versions=set(versions)-{0};need(history<=release_versions,'database has migration versions not in exact release');need(current['version']<=target,'database version is newer than release');pending=sorted(release_versions-history)
    common={'node':node,'region':region,'release_id':rid,'git_sha':git_sha,'current_version':current['version'],'target_version':target,'pending_versions':pending,'pending_count':len(pending),'physical_identity_digest':current['physical_identity_digest'],'baseline_sha256':baseline_sha,'postgresql_sslmode':'disable','business_counts':{k:current[k] for k in ('users','owners','orders')}}
    if action=='preflight':
        print(json.dumps({**common,'status':'LOCAL_DATABASE_PREFLIGHT_PASS','database_writes':False}));return
    expected=spec['preflight'];need(expected['status']=='LOCAL_DATABASE_PREFLIGHT_PASS' and expected['physical_identity_digest']==current['physical_identity_digest'] and expected['baseline_sha256']==baseline_sha and expected['pending_versions']==pending,'database changed after preflight')
    backup_dir=ROOT/'state/db-backups'/rid;backup=backup_dir/'before.dump';backup_receipt=backup_dir/'receipt.json'
    if action=='backup':
        if not pending:
            print(json.dumps({**common,'status':'LOCAL_DATABASE_ALREADY_CURRENT','database_writes':False,'backup_required':False}));return
        if backup_receipt.is_file() and backup.is_file():
            b=json.loads(backup_receipt.read_text());need(b['git_sha']==git_sha and b['physical_identity_digest']==current['physical_identity_digest'] and b['backup_sha256']==sha_file(backup),'existing backup receipt mismatch');print(json.dumps({**common,**b,'status':'LOCAL_BACKUP_VERIFIED','database_writes':False,'backup_reused':True}));return
        need(not backup_dir.exists(),'unexpected backup directory without valid receipt');backup_dir.parent.mkdir(mode=0o700,parents=True,exist_ok=True);backup_dir.mkdir(mode=0o700)
        q=run([str(client/'pg_dump'),'--version'],env);m=re.search(r'(\d+)\.',q);need(m and int(m.group(1))==18,'PostgreSQL 18 pg_dump required')
        need(shutil.disk_usage(ROOT).free>max(3*current['size'],100*1024*1024),'backup free space insufficient')
        run([str(client/'pg_dump'),*args,'-w','-Fc','--no-owner','--no-acl','--file',str(backup)],env,timeout=300);need(backup.is_file() and backup.stat().st_size>0,'database backup missing')
        listing=run([str(client/'pg_restore'),'-l',str(backup)],env,timeout=60);need(all(x in listing for x in ('goose_db_version','user_account','device_info')),'database backup listing incomplete')
        rec={**common,'status':'LOCAL_BACKUP_VERIFIED','backup_required':True,'backup_sha256':sha_file(backup),'backup_bytes':backup.stat().st_size,'database_writes':False};backup_receipt.write_text(json.dumps(rec,indent=2)+'\n');backup_receipt.chmod(0o600);print(json.dumps(rec));return
    if action=='migrate':
        if not pending:
            print(json.dumps({**common,'status':'LOCAL_DATABASE_ALREADY_CURRENT','database_writes':False,'schema_down_executed':False}));return
        need(spec.get('all_backups_verified') is True and backup_receipt.is_file() and backup.is_file(),'all-region backup gate missing')
        b=json.loads(backup_receipt.read_text());need(b['backup_sha256']==sha_file(backup) and b['git_sha']==git_sha and b['physical_identity_digest']==current['physical_identity_digest'],'backup validation failed')
        genv={**env,'GOOSE_DRIVER':'postgres','GOOSE_DBSTRING':goose_dsn};v=run([str(goose),'-dir',str(migrations),'version'],genv,timeout=60);need(re.search(r'\bversion\s+'+str(current['version'])+r'\b',v,re.I),'Goose version does not match readback')
        attempt=backup_dir/'migration-attempt.json';need(not attempt.exists(),'unresolved previous migration attempt');attempt.write_text(json.dumps({'release_id':rid,'git_sha':git_sha,'from_version':current['version'],'target_version':target})+'\n');attempt.chmod(0o600)
        run([str(goose),'-dir',str(migrations),'-allow-missing','up'],genv,timeout=600)
        after=facts();need(after['version']==target and (set(after['history'])-{0})==release_versions,'post-migration history mismatch');need(all(after[k]==current[k] for k in ('users','owners','orders')),'business row counts changed unexpectedly')
        rec={**common,'status':'LOCAL_DATABASE_MIGRATION_VERIFIED','from_version':current['version'],'to_version':target,'applied_versions':pending,'database_writes':True,'backup_verified':True,'schema_down_executed':False,'business_counts_preserved':True};(backup_dir/'migration-receipt.json').write_text(json.dumps(rec,indent=2)+'\n');print(json.dumps(rec));return
    raise RuntimeError('invalid database release action')

if __name__=='__main__':
    try:main()
    except Exception as e:
        print(json.dumps({'status':'LOCAL_DATABASE_RELEASE_BLOCKED','error_type':type(e).__name__,'reason':str(e) if isinstance(e,RuntimeError) else 'validation failed','database_writes':False}));raise SystemExit(2)
