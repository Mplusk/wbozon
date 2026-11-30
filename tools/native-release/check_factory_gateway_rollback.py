"""Offline rollback rehearsal: separate gateway DB keeps uncertainty.

Both service trees must be git-archived into isolated directories by CI. This
does not exercise systemd, a live n8n, provider APIs, or production credentials.
"""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile


def run(python, service, env, body):
    code = "import sys; sys.path.insert(0,sys.argv[1]); " + body
    subprocess.run([python, '-B', '-I', '-c', code, str(service)], env=env,
                   check=True, timeout=30)


def check_model_rollback(python, previous, candidate, env):
    # Use the real vault in both service generations. A site rollback must
    # preserve a newly supported ID even when the previous reader rejects it.
    setup = ("import content_factory_ai as ai, os, portal; "
             "v=portal.Vault(os.environ['VAULT_PATH'], portal.secret_file('VAULT_KEY_FILE',True)); "
             "text='gpt-6.2-sol'; gemini='models/gemini-3.1-flash-image'; "
             "image='gpt-image-2.6-sunburst'\n")
    run(python, previous, env, setup + "ai.save_models(v, text, gemini, '')")
    run(python, candidate, env, setup +
        "assert ai.selected_models(v)['models'] == {'text':text,'image':gemini,'video':None}\n"
        "ai.save_models(v, text, image, '')")
    run(python, previous, env, setup +
        "assert ai.snapshot(v)['ai_settings']['image_model'] == image\n"
        "try:\n    ai.selected_models(v)\nexcept ValueError:\n    pass\n"
        "else:\n    raise AssertionError('Earlier reader unexpectedly supports OpenAI image selection')")
    run(python, candidate, env, setup +
        "assert ai.selected_models(v)['models'] == {'text':text,'image':image,'video':None}")


def check_accounts_rollback(python, previous, candidate, env):
    setup = ("import os, portal, content_factory_live_schedule as schedule; "
             "v=portal.Vault(os.environ['VAULT_PATH'], portal.secret_file('VAULT_KEY_FILE',True)); "
             "ig='17841400000001001'\n")
    run(python, previous, env, setup + "schedule.compare_and_save(v, 0, '10:00', '12:00')")
    run(python, candidate, env, setup +
        "import content_factory_accounts as accounts\n"
        "before=accounts.public_state(v); assert before['selected_account_id']==accounts.LEGACY_ACCOUNT_ID\n"
        "accounts.add(v, ig, before['revision']); nonce=accounts.challenge(v)['nonce']\n"
        "assert accounts.complete(v, ig, nonce, 'verified', 'offline_fixture')['updated']\n"
        "accounts.select(v, ig, accounts.public_state(v)['revision'])")
    run(python, previous, env, setup + "schedule.compare_and_save(v, 1, '10:05', '12:30')")
    run(python, candidate, env, setup +
        "import content_factory_accounts as accounts\n"
        "assert accounts.selected_account_id(v)==ig\n"
        "assert schedule.read(v)['generation_time']=='10:05'\n"
        "assert accounts.challenge(v)=={'pending':False}")


def check_profile_rollback(python, previous, candidate, env):
    # Use an independent vault so this rehearsal can also run on its own.
    env = {**env, 'VAULT_PATH':str(Path(env['VAULT_PATH']).with_name('profiles.db'))}
    setup = ("import os, portal, content_factory_accounts as accounts, content_factory_live_schedule as schedule\n"
             "from datetime import datetime,timedelta\n"
             "v=portal.Vault(os.environ['VAULT_PATH'],portal.secret_file('VAULT_KEY_FILE',True))\n"
             "old=accounts.LEGACY_ACCOUNT_ID; ig='17841499999999999999999999999999'\n"
             "now=datetime.fromisoformat('2026-11-30T10:00:00+03:00')\n")
    run(python, previous, env, setup +
        "schedule.compare_and_save(v,0,'10:00','12:00')\n"
        "accounts.add(v,ig,0); nonce=accounts.challenge(v)['nonce']\n"
        "assert accounts.complete(v,ig,nonce,'verified','offline_profile')['updated']")
    rules = ("keys=('instagram_account_id','enabled','generation_time','publication_time','days')\n"
             "def rows(): return [{k:a[k] for k in keys} for a in accounts.schedule_state(v)['accounts']]\n")
    run(python, candidate, env, setup + rules +
        "state=accounts.schedule_state(v); assert [a['enabled'] for a in rows()]==[True,False]\n"
        "values=rows(); values[0].update(days=[1],publication_time='11:00'); "
        "values[1].update(enabled=True,days=[1,4],publication_time='12:34')\n"
        "accounts.save_schedules(v,state['revision'],state['schedule_revision'],values)\n"
        "first=schedule.claim_due_multi(v,now); assert first['instagram_account_id']==old\n"
        "args=(v,'1001',old,first['local_date'],first['revision'],now)\n"
        "assert schedule.acquire_budget(*args)['granted'] and schedule.begin_budget(*args)['begun']")
    run(python, previous, env, setup +
        "before=accounts.public_state(v); assert before['selected_account_id']==old\n"
        "accounts.select(v,ig,before['revision']); schedule.compare_and_save(v,1,'08:00','09:00')\n"
        "assert schedule.latest_claim(v,old,now)['state']=='started'")
    run(python, candidate, env, setup + rules +
        "state=accounts.schedule_state(v); assert state['selected_account_id']==ig\n"
        "assert [(r['enabled'],r['generation_time'],r['publication_time'],r['days']) for r in rows()]"
        "==[(True,'10:00','11:00',[1]),(True,'10:00','12:34',[1,4])]\n"
        "later=now+timedelta(minutes=3); next_job=schedule.claim_due_multi(v,later)\n"
        "assert next_job['instagram_account_id']==ig and next_job['scheduled_at'].endswith('12:34:00+03:00')\n"
        "pending=(v,'1002',ig,next_job['local_date'],next_job['revision'],later)\n"
        "assert not schedule.acquire_budget(*pending)['granted']\n"
        "writing=(v,'1001',old,next_job['local_date'],next_job['revision'],later)\n"
        "assert not schedule.begin_budget(*writing)['begun']\n"
        "assert schedule.claim_statuses_all(v,later)['budget_reconciliation']['execution_id']=='1001'\n"
        "assert schedule.release_budget(*writing,outcome='reserved')['released']\n"
        "assert schedule.acquire_budget(*pending)['granted'] and schedule.release_budget(*pending,outcome='denied')['released']\n"
        "assert schedule.latest_claim(v,ig,later)['state']=='budget_denied'")
    run(python, previous, env, setup + "assert schedule.latest_claim(v,ig,now)['state']=='missed'")


def check_product_rollback(python, previous, candidate, env):
    env = {**env, 'VAULT_PATH':str(Path(env['VAULT_PATH']).with_name('product-schedules.db'))}
    setup = ("import os, portal, content_factory_accounts as accounts, content_factory_live_schedule as schedule\n"
             "from datetime import datetime,timedelta\n"
             "v=portal.Vault(os.environ['VAULT_PATH'],portal.secret_file('VAULT_KEY_FILE',True))\n"
             "old=accounts.LEGACY_ACCOUNT_ID; other='17849900000000002'\n"
             "now=datetime.fromisoformat('2026-11-30T10:00:00+03:00')\n")
    run(python, previous, env, setup +
        "schedule.compare_and_save(v,0,'10:00','12:00')\n"
        "accounts.add(v,other,0); nonce=accounts.challenge(v)['nonce']\n"
        "assert accounts.complete(v,other,nonce,'verified','fixture_shop')['updated']\n"
        "state=accounts.schedule_state(v)\n"
        "keys=('instagram_account_id','enabled','generation_time','publication_time','days')\n"
        "rows=[{k:r[k] for k in keys} for r in state['accounts']]\n"
        "accounts.save_schedules(v,state['revision'],state['schedule_revision'],rows)\n"
        "assert schedule.claim_due_multi(v,now)['media_type']=='reel'")
    run(python, candidate, env, setup +
        "state=accounts.schedule_state(v,products=True)\n"
        "keys=('instagram_account_id','enabled','generation_time','publication_time','product_key','photo_days','reel_days')\n"
        "rows=[{k:r[k] for k in keys} for r in state['accounts']]\n"
        "rows[1].update(product_key='fixture:second',photo_days=[1],reel_days=[],enabled=True)\n"
        "accounts.save_product_schedules(v,state['revision'],state['schedule_revision'],rows,{'fixture:second'},rights_confirmed=True)\n"
        "new=schedule.claim_due_multi(v,now,products=True)\n"
        "assert (new['product_key'],new['media_type'],new['instagram_account_id'])==('fixture:second','image',other)")
    run(python, previous, env, setup +
        "import sqlite3\n"
        "with sqlite3.connect(v.path) as db:\n"
        "    def snap(): return tuple(db.execute('SELECT * FROM '+name+' ORDER BY rowid').fetchall() "
        "for name in ('vault','content_factory_schedule_claims','cf_schedule_dispatch','cf_schedule_products','cf_product_rights_audit'))\n"
        "    before=snap()\n"
        "    for old_client in (lambda:schedule.claim_due_multi(v,now+timedelta(minutes=5)),"
        "lambda:accounts.save_schedules(v,2,3,[])):\n"
        "        try: old_client()\n"
        "        except ValueError: pass\n"
        "        else: raise AssertionError('Previous client must refuse product schedules')\n"
        "    assert snap()==before")
    run(python, candidate, env, setup +
        "jobs={}\n"
        "for i in (1,2):\n"
        "    t=now+timedelta(minutes=i); job=schedule.claim_due_multi(v,t,products=True)\n"
        "    jobs[job['instagram_account_id']]=job['product_key'],job['media_type']\n"
        "    assert schedule.skip_claim(v,job['instagram_account_id'],job['local_date'],job['revision'],t)['skipped']\n"
        "assert jobs=={old:('ozon:300023','reel'),other:('fixture:second','image')}\n"
        "assert not schedule.claim_due_multi(v,now+timedelta(minutes=3),products=True)['claimed']")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--previous', required=True, type=Path)
    parser.add_argument('--model-predecessor', type=Path)
    parser.add_argument('--accounts-predecessor', type=Path)
    parser.add_argument('--profile-predecessor', type=Path)
    parser.add_argument('--product-predecessor', type=Path)
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--python', required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='factory-rollback-') as temp:
        base=Path(temp); data=base/'gateway'; data.mkdir()
        for name,contents in (('session',b's'*64),('vault-key',b'v'*32),('gateway-key',b'k'*32),
                              ('read-hash',b'f'*64),('smtp',b'synthetic')):
            (base/name).write_bytes(contents)
        env={key:value for key,value in os.environ.items() if key in ('PATH','SYSTEMROOT','WINDIR','TEMP','TMP')}
        env.update(DATABASE_PATH=str(base/'login.db'),VAULT_PATH=str(base/'vault.db'),
                   SESSION_SECRET_FILE=str(base/'session'),VAULT_KEY_FILE=str(base/'vault-key'),
                   READ_TOKEN_HASH_FILE=str(base/'read-hash'),SMTP_PASSWORD_FILE=str(base/'smtp'),
                   CF_BUDGET_GATEWAY_ENABLED='1', CF_BUDGET_STAGING_VERIFIED='1',
                   CF_BUDGET_SCOPE_CONFIRMED='1',CF_GATEWAY_DATA_DIR=str(data),
                   CF_GATEWAY_HMAC_KEY_FILE=str(base/'gateway-key'))
        run(args.python,args.candidate,env,
            "import portal; p=portal.create_portal(); g=p.budget_gateway; "
            "assert g is not None and not g.ready(); f=g.fence; f.arm(lambda:True); "
            "o='a'*64; b={'synthetic':'binding'}; q=f.prepare(o,'budget','factory-budget',b); "
            "assert f.dispatch(q,o,b,lambda:'unknown')=='unknown'; assert not f.is_ready()")
        run(args.python,args.previous,env,
            "import portal; p=portal.create_portal(); assert not hasattr(p,'budget_gateway')")
        run(args.python,args.candidate,env,
            "import portal,sqlite3; p=portal.create_portal(); f=p.budget_gateway.fence; "
            "assert not f.is_ready(); db=sqlite3.connect(f.path); "
            "assert db.execute(\"SELECT count(*) FROM fence_proposal WHERE state='unknown'\").fetchone()[0]==1; db.close()")
        if args.model_predecessor:
            check_model_rollback(args.python, args.model_predecessor, args.candidate, env)
            print('PASS: Gemini and OpenAI selections survive a portal rollback and restart')
        if args.accounts_predecessor:
            check_accounts_rollback(args.python, args.accounts_predecessor, args.candidate, env)
            print('PASS: Instagram destination survives schedule-service rollback and restart')
        if args.profile_predecessor:
            check_profile_rollback(args.python, args.profile_predecessor, args.candidate, env)
            print('PASS: per-profile schedules, outstanding jobs and budget ownership survive rollback and restart')
        if args.product_predecessor:
            check_product_rollback(args.python, args.product_predecessor, args.candidate, env)
            print('PASS: previous scheduler preserves product rules and pending jobs without generating the wrong product')
    print('PASS: gateway unknown state survives previous-service rollback and restart')


if __name__ == '__main__': main()
