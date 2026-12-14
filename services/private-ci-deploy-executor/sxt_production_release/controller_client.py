"""The production operator obtains live CI proof from the fixed local Controller.
Existing deployment callback key is read from its protected file, never logged.
This endpoint is read-only and cannot queue or start a production deployment.
"""
import json
import pathlib
import stat
import urllib.error
import urllib.request

URL = 'http://127.0.0.1:8765/internal/deployments/sxt-production-proof'
KEY_FILE = pathlib.Path('/home/xiaowu/.config/private-ci/deploy_callback_api_key')

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None


def fetch(sha,job):
    if not KEY_FILE.is_file() or KEY_FILE.is_symlink() or stat.S_IMODE(KEY_FILE.stat().st_mode)!=0o600:
        raise RuntimeError('FIXED_CONTROLLER_CALLBACK_KEY_UNAVAILABLE')
    key=KEY_FILE.read_text().strip()
    if not key:raise RuntimeError('FIXED_CONTROLLER_CALLBACK_KEY_UNAVAILABLE')
    request=urllib.request.Request(URL,data=json.dumps({'commit_sha':sha,'private_ci_job_id':job}).encode(),method='POST',headers={'X-Deployment-Callback-Key':key,'Content-Type':'application/json'})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(request,timeout=45) as response:
            result=json.load(response)
    except urllib.error.HTTPError as e:
        raise RuntimeError('PRODUCTION_PROOF_CONTROLLER_REJECTED_HTTP_'+str(e.code)) from None
    except (OSError,ValueError):
        raise RuntimeError('PRODUCTION_PROOF_CONTROLLER_UNAVAILABLE') from None
    if result.get('ok') is not True or not isinstance(result.get('proof'),dict):raise RuntimeError('INVALID_CONTROLLER_PROOF')
    return result['proof']
