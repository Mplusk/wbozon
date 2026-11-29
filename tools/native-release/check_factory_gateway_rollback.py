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


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--previous', required=True, type=Path)
    parser.add_argument('--model-predecessor', type=Path)
    parser.add_argument('--accounts-predecessor', type=Path)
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
    print('PASS: gateway unknown state survives previous-service rollback and restart')


if __name__ == '__main__': main()
