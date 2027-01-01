"""One-off, opt-in retirement of a healthy but INCOMPLETE 0.2.0 mock run.
The shipped installer and its normal watch_finished policy stay unchanged.
Only use on an idle, co-hosted lab. No backup, no customer traffic generator.
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess as sp
import sys
import tempfile
import time
import zipfile
from pathlib import Path as P

BUILD = '0.2.2-beta.6'
PIN = '874a082ffc540cfef8563f02e3164bad787ecd4537fb434b42fc0e4e0bd9e77d'
MANIFEST = '4dfbfa929b3eaea453ebd7e2fbf3f8c69c5e5b9a95d8704bb5f00403e16cbc2b'
ARCHIVE = P('/root') / ('Harvey-Cloud-' + BUILD + '.zip')
WATCH = 'harveycloud020-watch'
BASE = P('/opt/harvey-cloud-020')
H = BASE / '.hc'
STATE = P('/root/harvey-early6-run')
PERSONAL = 'harvey-web-delivery-1'
TUNNEL = 'harveycloud020-tunnel'
phase = 'init'


def need(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def say(msg):
    global phase
    phase = msg
    print(time.strftime('%FT%TZ', time.gmtime()), msg, flush=True)


def out(*args, timeout=45):
    p = sp.run(args, stdout=sp.PIPE, text=True, timeout=timeout)
    need(p.returncode == 0, 'Failed: ' + ' '.join(map(str, args[:3])))
    return p.stdout.strip()


def inspect(*names):
    rows = json.loads(out('docker', 'inspect', '--type=container', *names))
    need(len(rows) == len(names), 'incomplete inspection')
    return rows


def uid(row):
    return [row['Id'], row['State']['StartedAt'], row['RestartCount'], row['Image']]


def healthy(row, health=True):
    s = row['State']
    need(s['Status'] == 'running' and not s['OOMKilled'] and not row['RestartCount']
         and (not health or s['Health']['Status'] == 'healthy'), 'unhealthy: ' + row['Name'])


def fleet():
    names = [PERSONAL, TUNNEL] + ['harveycloud020-' + k + '-1' for k in m.ALL]
    rows = inspect(*names)
    for n, r in zip(names, rows):
        healthy(r, n != TUNNEL)
        if n in names[2:7]:
            need(not any(x.startswith(('HC_SELLER=', 'HC_ALLOW_LIVE=')) for x in r['Config']['Env']),
                 'live environment')
    return [uid(r) for r in rows]


def unit(name):
    keys = 'LoadState,ActiveState,SubState,Result,Triggers,InvocationID,MainPID,Job'
    raw = out('systemctl', 'show', '--no-pager', '-p', keys, name)
    return dict(x.split('=', 1) for x in raw.splitlines() if '=' in x)


def quiet(name):
    state = unit(name)
    need(state.get('LoadState') in ('loaded', 'not-found') and state.get('ActiveState') == 'inactive'
         and state.get('SubState') == 'dead' and state.get('MainPID', '0') == '0'
         and state.get('Job', '') in ('', '0'), 'not idle: ' + name)


def scheduled():
    ids = []
    for t in timers:
        row = unit(t + '.timer')
        need(row.get('ActiveState') == 'active' and row.get('SubState') == 'waiting'
             and row.get('Triggers') == t + '.service', 'timer mismatch: ' + t)
        quiet(t + '.service')
        ids.append(row.get('InvocationID'))
    s = unit(controller)
    need(s.get('ActiveState') == 'active' and s.get('SubState') == 'running'
         and int(s['MainPID']) > 1, 'controller changed')
    return ids + [s['InvocationID'], s['MainPID']]


def stopped():
    for t in timers:
        quiet(t + '.timer')
        quiet(t + '.service')
    quiet(controller)


def pin():
    need(not ARCHIVE.is_symlink() and ARCHIVE.is_file() and ARCHIVE.stat().st_uid == 0
         and not ARCHIVE.stat().st_mode & 0o022 and hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() == PIN,
         'wrong beta.6 archive')


def logs(cid):
    raw = out('docker', 'logs', '--tail', '5000', cid)
    rows = raw.splitlines()
    need(rows and all('异常 0 次' in x and x.endswith('全部在线') for x in rows), 'bad observation log')
    last = re.search(r'已观察 (\d+) 秒', rows[-1])
    need(last and int(last[1]) < 259200, 'no early switch needed')
    return raw


def old_watch():
    row, = inspect(WATCH)
    healthy(row, False)
    cmd = row['Config']['Cmd']
    label = (row['Config'].get('Labels') or {}).get('harvey.recovery.' + day)
    known = ('/srv/app/cloud_watch.py' in cmd and '259200' in cmd) or (
        cmd[:6] == ['python', '-I', '-S', '-B', '-u', '-c'] and len(cmd) == 7
        and hashlib.sha256(cmd[-1].encode()).hexdigest() == label
        == '73f33db976cc91c8606d94db9f397073543fb08cf3548efc329169a91e92c544')
    need(row['Name'] == '/' + WATCH and row['Id'].startswith(cid_arg) and known
         and row['Image'] == (H / 'image').read_text().strip(), 'wrong observer')
    logs(row['Id'])
    return uid(row)


def mock_only():
    for path in [P('.env'), m.LIVE, H / 'recovery.pending']:
        need(not os.path.lexists(path), 'unexpected ' + str(path))
    need((H / 'version').read_text().strip() == '0.2.0', 'source is not 0.2.0')
    u.check_base_files()
    need(hashlib.sha256(P('compose.vps.yml').read_bytes()).hexdigest() in u.OLD_CONFIGS,
         'unexpected compose')
    need('harveycloud020_ops' not in out('docker', 'volume', 'ls', '-q').splitlines(),
         'unclaimed ops volume')
    mark = m.original()
    need(mark, 'missing co-host')
    m.capacity(832)
    old = out('docker', 'image', 'inspect', '-f', '{{.Id}}', u.OLD_IMAGE)
    need(old and old == (H / 'image').read_text().strip(), 'old image changed')
    u.verify_running_containers(old, '0.2.0')
    for port, service in [(18721, 'portal'), (18722, 'ops'), (18722, 'stores')]:
        path = '/healthz' + ('/stores' if service == 'stores' else '')
        r = json.loads(out('curl', '--noproxy', '*', '-fsS', '--max-time', '8',
                           f'http://127.0.0.1:{port}{path}'))
        need(r.get('ok') is True and r.get('version') == '0.2.0' and r.get('service') == service,
             'old health: ' + service)
    return mark, fleet()


def write(name, data):
    with (STATE / name).open('x') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def retire(w, ids):
    say('ARCHIVE_INCOMPLETE')
    write('before.json', dict(result='INTERRUPTED_NOT_PASSED', watcher=w, log=logs(w[0])))
    need(scheduled() == ids and old_watch() == w, 'inputs changed')
    say('STOP_OLD_TIMERS_AND_CONTROLLER')
    out('systemctl', 'stop', *(t + '.timer' for t in timers))
    for t in timers:
        quiet(t + '.timer')
        quiet(t + '.service')
    need(unit(controller)['InvocationID'] == ids[-2], 'controller changed')
    out('systemctl', 'stop', controller)
    stopped()
    need(old_watch() == w, 'watch changed')
    out('docker', 'stop', '--time', '15', w[0])
    row, = inspect(WATCH)
    need(uid(row) == w and row['State']['Status'] == 'exited' and not row['State']['OOMKilled'],
         'old observer did not stop cleanly')
    m.archive_watch(WATCH)
    archive = H / 'watch-history' / (w[0] + '.json')
    need(json.loads(archive.read_text())['log'] == logs(w[0]), 'archive mismatch')
    write('old.json', dict(result='INTERRUPTED_NOT_PASSED', archive=str(archive),
                           sha256=hashlib.sha256(archive.read_bytes()).hexdigest()))
    print('ARCHIVED_NOT_PASSED', archive, flush=True)


def switch():
    say('MOCK_ONLY_CHECK')
    w = old_watch()
    ids = scheduled()
    baseline = mock_only()
    need(not STATE.exists(), 'existing run: inspect its status')
    need(not out('docker', 'image', 'ls', '-q', m.IMAGE), 'refuse to overwrite another 0.2.2 tag')
    with tempfile.TemporaryDirectory(dir='/opt', prefix='harvey-stage-') as folder:
        stage = P(folder)
        need(u.stage_archive(ARCHIVE, stage) == MANIFEST, 'wrong manifest')
        tag = 'harvey-lab:early6-' + secrets.token_hex(5)
        say('PREBUILD_WITH_OLD_JOBS_INTACT')
        m.command('docker', 'build', '-q', '-t', tag, str(stage), timeout=900)
        image = out('docker', 'image', 'inspect', '-f', '{{.Id}}', tag)
        need(re.fullmatch('sha256:[a-f0-9]{64}', image), 'build not verified')
        pin()
        need(mock_only() == baseline and old_watch() == w and scheduled() == ids, 'baseline changed')
        mark, before = baseline
        (stage / '.hc').mkdir(mode=0o700)
        for k, v in [('version', m.VERSION), ('build', BUILD), ('manifest', MANIFEST),
                     ('image', image), ('original-project', mark[0])]:
            (stage / '.hc' / k).write_text(v if k == 'image' else v + '\n')
        STATE.mkdir(mode=0o700)
        write('source.json', dict(personal=before[:2], mark=mark, target=image, day=day))
        retire(w, ids)
        stopped()
        need(mock_only() == baseline, 'old services changed before switch')
        need(not out('docker', 'image', 'ls', '-q', m.IMAGE), 'tag changed')
        out('docker', 'tag', image, m.IMAGE)
        say('SWITCH_WITH_ORIGINAL_ROLLBACK')
        u.switch(stage, mark)
    snapshot = installed()
    write('installed.json', snapshot)
    say('BETA6_UPGRADE_OK')


def installed():
    pin()
    stopped()
    info = json.loads((STATE / 'source.json').read_text())
    need(info['day'] == day and (H / 'build').read_text().strip() == BUILD and
"""One-off, opt-in retirement of a healthy but INCOMPLETE 0.2.0 mock run.
The shipped installer and its normal watch_finished policy stay unchanged.
Only use on an idle, co-hosted lab. No backup, no customer traffic generator.
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess as sp
import sys
import tempfile
import time
import zipfile
from pathlib import Path as P

BUILD = '0.2.2-beta.6'
PIN = '874a082ffc540cfef8563f02e3164bad787ecd4537fb434b42fc0e4e0bd9e77d'
MANIFEST = '4dfbfa929b3eaea453ebd7e2fbf3f8c69c5e5b9a95d8704bb5f00403e16cbc2b'
ARCHIVE = P('/root') / ('Harvey-Cloud-' + BUILD + '.zip')
WATCH = 'harveycloud020-watch'
BASE = P('/opt/harvey-cloud-020')
H = BASE / '.hc'
STATE = P('/root/harvey-early6-run')
PERSONAL = 'harvey-web-delivery-1'
TUNNEL = 'harveycloud020-tunnel'
phase = 'init'


def need(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def say(msg):
    global phase
    phase = msg
    print(time.strftime('%FT%TZ', time.gmtime()), msg, flush=True)


def out(*args, timeout=45):
    p = sp.run(args, stdout=sp.PIPE, text=True, timeout=timeout)
    need(p.returncode == 0, 'Failed: ' + ' '.join(map(str, args[:3])))
    return p.stdout.strip()


def inspect(*names):
    rows = json.loads(out('docker', 'inspect', '--type=container', *names))
    need(len(rows) == len(names), 'incomplete inspection')
    return rows


def uid(row):
    return [row['Id'], row['State']['StartedAt'], row['RestartCount'], row['Image']]


def healthy(row, health=True):
    s = row['State']
    need(s['Status'] == 'running' and not s['OOMKilled'] and not row['RestartCount']
         and (not health or s['Health']['Status'] == 'healthy'), 'unhealthy: ' + row['Name'])


def fleet():
    names = [PERSONAL, TUNNEL] + ['harveycloud020-' + k + '-1' for k in m.ALL]
    rows = inspect(*names)
    for n, r in zip(names, rows):
        healthy(r, n != TUNNEL)
        if n in names[2:7]:
            need(not any(x.startswith(('HC_SELLER=', 'HC_ALLOW_LIVE=')) for x in r['Config']['Env']),
                 'live environment')
    return [uid(r) for r in rows]


def unit(name):
    keys = 'LoadState,ActiveState,SubState,Result,Triggers,InvocationID,MainPID,Job'
    p = sp.run(['systemctl','show','--no-pager','-p',keys,name],
               text=True, stdout=sp.PIPE,timeout=20)
    s = dict(x.split('=',1) for x in p.stdout.splitlines() if '=' in x)
    need(p.returncode==0 or (p.returncode==4 and s.get('LoadState')=='not-found'),
         'systemctl show failed: '+name)
    return s


def quiet(name):
    state = unit(name)
    need(state.get('LoadState') in ('loaded', 'not-found') and state.get('ActiveState') == 'inactive'
         and state.get('SubState') == 'dead' and state.get('MainPID', '0') == '0'
         and state.get('Job', '') in ('', '0'), 'not idle: ' + name)


def scheduled():
    ids = []
    for t in timers:
        row = unit(t + '.timer')
        need(row.get('ActiveState') == 'active' and row.get('SubState') == 'waiting'
             and row.get('Triggers') == t + '.service', 'timer mismatch: ' + t)
        quiet(t + '.service')
        ids.append(row.get('InvocationID'))
    s = unit(controller)
    need(s.get('ActiveState') == 'active' and s.get('SubState') == 'running'
         and int(s['MainPID']) > 1, 'controller changed')
    return ids + [s['InvocationID'], s['MainPID']]


def stopped():
    for t in timers:
        quiet(t + '.timer')
        quiet(t + '.service')
    quiet(controller)


def pin():
    need(not ARCHIVE.is_symlink() and ARCHIVE.is_file() and ARCHIVE.stat().st_uid == 0
         and not ARCHIVE.stat().st_mode & 0o022 and hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() == PIN,
         'wrong beta.6 archive')


def logs(cid):
    for _ in range(20):
        raw = out('docker', 'logs', '--tail', '5000', cid)
        if raw:
            break
        time.sleep(1)
    need(raw, 'observation has no samples yet')
    rows = raw.splitlines()
    need(rows and all('异常 0 次' in x and x.endswith('全部在线') for x in rows), 'bad observation log')
    last = re.search(r'已观察 (\d+) 秒', rows[-1])
    need(last and int(last[1]) < 259200, 'no early switch needed')
    return raw


def old_watch():
    row, = inspect(WATCH)
    healthy(row, False)
    cmd = row['Config']['Cmd']
    label = (row['Config'].get('Labels') or {}).get('harvey.recovery.' + day)
    known = ('/srv/app/cloud_watch.py' in cmd and '259200' in cmd) or (
        cmd[:6] == ['python', '-I', '-S', '-B', '-u', '-c'] and len(cmd) == 7
        and hashlib.sha256(cmd[-1].encode()).hexdigest() == label
        == '73f33db976cc91c8606d94db9f397073543fb08cf3548efc329169a91e92c544')
    need(row['Name'] == '/' + WATCH and row['Id'].startswith(cid_arg) and known
         and row['Image'] == (H / 'image').read_text().strip(), 'wrong observer')
    logs(row['Id'])
    return uid(row)


def mock_only():
    for path in [P('.env'), m.LIVE, H / 'recovery.pending']:
        need(not os.path.lexists(path), 'unexpected ' + str(path))
    need((H / 'version').read_text().strip() == '0.2.0', 'source is not 0.2.0')
    u.check_base_files()
    need(hashlib.sha256(P('compose.vps.yml').read_bytes()).hexdigest() in u.OLD_CONFIGS,
         'unexpected compose')
    need('harveycloud020_ops' not in out('docker', 'volume', 'ls', '-q').splitlines(),
         'unclaimed ops volume')
    mark = m.original()
    need(mark, 'missing co-host')
    m.capacity(832)
    old = out('docker', 'image', 'inspect', '-f', '{{.Id}}', u.OLD_IMAGE)
    need(old and old == (H / 'image').read_text().strip(), 'old image changed')
    u.verify_running_containers(old, '0.2.0')
    for port, service in [(18721, 'portal'), (18722, 'ops'), (18722, 'stores')]:
        path = '/healthz' + ('/stores' if service == 'stores' else '')
        r = json.loads(out('curl', '--noproxy', '*', '-fsS', '--max-time', '8',
                           f'http://127.0.0.1:{port}{path}'))
        need(r.get('ok') is True and r.get('version') == '0.2.0' and r.get('service') == service,
             'old health: ' + service)
    return mark, fleet()


def write(name, data):
    with (STATE / name).open('x') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def retire(w, ids):
    say('ARCHIVE_INCOMPLETE')
    write('before.json', dict(result='INTERRUPTED_NOT_PASSED', watcher=w, log=logs(w[0])))
    need(scheduled() == ids and old_watch() == w, 'inputs changed')
    say('STOP_OLD_TIMERS_AND_CONTROLLER')
    out('systemctl', 'stop', *(t + '.timer' for t in timers))
    for t in timers:
        quiet(t + '.timer')
        quiet(t + '.service')
    need(unit(controller)['InvocationID'] == ids[-2], 'controller changed')
    out('systemctl', 'stop', controller)
    stopped()
    need(old_watch() == w, 'watch changed')
    out('docker', 'stop', '--time', '15', w[0])
    row, = inspect(WATCH)
    need(uid(row) == w and row['State']['Status'] == 'exited' and not row['State']['OOMKilled'],
         'old observer did not stop cleanly')
    m.archive_watch(WATCH)
    archive = H / 'watch-history' / (w[0] + '.json')
    need(json.loads(archive.read_text())['log'] == logs(w[0]), 'archive mismatch')
    write('old.json', dict(result='INTERRUPTED_NOT_PASSED', archive=str(archive),
                           sha256=hashlib.sha256(archive.read_bytes()).hexdigest()))
    print('ARCHIVED_NOT_PASSED', archive, flush=True)


def switch():
    say('MOCK_ONLY_CHECK')
    need(not os.path.lexists(m.LIVE), 'refuse live configuration')
    w = old_watch()
    ids = scheduled()
    baseline = mock_only()
    need(not STATE.exists(), 'existing run: inspect its status')
    need(not out('docker', 'image', 'ls', '-q', m.IMAGE), 'refuse to overwrite another 0.2.2 tag')
    with tempfile.TemporaryDirectory(dir='/opt', prefix='harvey-stage-') as folder:
        stage = P(folder)
        need(u.stage_archive(ARCHIVE, stage) == MANIFEST, 'wrong manifest')
        tag = 'harvey-lab:early6-' + secrets.token_hex(5)
        say('PREBUILD_WITH_OLD_JOBS_INTACT')
        m.command('docker', 'build', '-q', '-t', tag, str(stage), timeout=900)
        image = out('docker', 'image', 'inspect', '-f', '{{.Id}}', tag)
        need(re.fullmatch('sha256:[a-f0-9]{64}', image), 'build not verified')
        pin()
        need(mock_only() == baseline and old_watch() == w and scheduled() == ids, 'baseline changed')
        mark, before = baseline
        (stage / '.hc').mkdir(mode=0o700)
        for k, v in [('version', m.VERSION), ('build', BUILD), ('manifest', MANIFEST),
                     ('image', image), ('original-project', mark[0])]:
            (stage / '.hc' / k).write_text(v if k == 'image' else v + '\n')
        STATE.mkdir(mode=0o700)
        write('source.json', dict(personal=before[:2], mark=mark, target=image, day=day))
        retire(w, ids)
        stopped()
        need(mock_only() == baseline, 'old services changed before switch')
        need(not out('docker', 'image', 'ls', '-q', m.IMAGE), 'tag changed')
        out('docker', 'tag', image, m.IMAGE)
        say('SWITCH_WITH_ORIGINAL_ROLLBACK')
        u.switch(stage, mark)
    snapshot = installed()
    write('installed.json', snapshot)
    say('BETA6_UPGRADE_OK')


def installed():
    pin()
    stopped()
    info = json.loads((STATE / 'source.json').read_text())
    need(info['day'] == day and (H / 'build').read_text().strip() == BUILD and
         (H / 'version').read_text().strip() == m.VERSION and not os.path.lexists(m.LIVE)
         and (H / 'manifest').read_text().strip() == MANIFEST and
         (H / 'image').read_text().strip() == info['target'], 'not the selected mock build')
    m.check_image()
    m.status()
    m.ensure_original(tuple(info['mark']))
    current = fleet()
    need(current[:2] == info['personal'] and all(x[3] == info['target'] for x in current[2:]),
         'unexpected container change')
    return current

# This text goes only to the unprivileged, network=none, disposable container.
# Extend the release's seven-process test, keeping all of its existing checks.
EXTRA = r'''
            resp = await c.put(portal + "/api/settings", headers=h, json=dict(
                delay_min=0, delay_max=0, interval=0.1, channel="off"))
            resp.raise_for_status()
            n = 80
            lines = "\n".join(f"{slot}-tmp-{k:04d}" for k in range(n))
            r = await c.post(portal + "/api/cards", headers=h,
                             json={"item_id":"demo-card","lines":lines})
            require(r.raise_for_status().json()["added"] == n)
            async def send():
                start = time.monotonic()
                res = await c.post(portal + "/api/mock/event", headers=h, json=e)
                res.raise_for_status()
                latency.append((time.monotonic()-start)*1000)
            for k in range(n):
                e["order_id"] = f"stress-{k:04d}"
                await asyncio.gather(send(),send())
                async with asyncio.timeout(25):
                    while True:
                        r = await c.get(portal + "/api/dashboard",headers=h)
                        view = r.raise_for_status().json()
                        job = [j for j in view["jobs"] if j["order_id"] == e["order_id"]]
                        if job and job[0]["status"] == "sent":
                            require(len(job)==1 and job[0]["attempts"]==1)
                            break
                        await asyncio.sleep(0.25)
            require(view["stock"]==4)
            dbs = list((root / slot).rglob("store.db"))
            require(len(dbs)==1)
            import sqlite3
            con = sqlite3.connect(dbs[0].as_uri() + "?mode=ro", uri=True)
            expect = {"shared-001"} | {f"stress-{k:04d}" for k in range(n)}
            jobs = con.execute("select order_id,status,attempts from jobs").fetchall()
            cards = con.execute("select order_id from cards where status='used'").fetchall()
            require(len(cards)==len(jobs)==n+1)
            require({x[0] for x in cards}==expect=={x[0] for x in jobs if x[1:]==("sent",1)})
            require(con.execute("pragma quick_check").fetchone()==("ok",))
            con.close()
            print(slot, "verified", len(jobs), "unique shipments", len(cards), "used", flush=True)
'''


def bench_code():
    with zipfile.ZipFile(ARCHIVE) as z:
        test = z.read('tests/cloud_processes.py').decode()
        generate = z.read('deploy/generate.py').decode()
    anchor = '            require(len(d["jobs"]) == 1 and d["stock"] == 4)'
    need(test.count(anchor) == 1, 'unexpected harness')
    test = test.replace(anchor, anchor + '\n' + EXTRA).replace(
        'async def test(ports):', 'latency=[]\nasync def test(ports):')
    test = test.replace('        key = read_env("ops")', '        print("COLD_READY_SEC",round(time.monotonic()-cold,3),flush=True)\n        key = read_env("ops")')
    test = test.replace('            procs = {}','            cold=time.monotonic()\n            procs = {}')
    test += '''
            require(len(latency)==800)
            print("HTTP_OK", len(latency), "p95_ms", round(sorted(latency)[759],2),
                  "max_ms", round(max(latency),2),flush=True)
'''
    compile(test, '<seven-local>', 'exec')
    header = 'test_source=' + repr(test) + '\ngenerator=' + repr(generate) + '\n'
    return header + r'''
import os, sys, subprocess, resource, time
from pathlib import Path as P
base=P('/tmp/isolated')
base.mkdir()
(base/'tests').mkdir()
(base/'deploy').mkdir()
(base/'deploy/__init__.py').touch()
(base/'deploy/generate.py').write_text(generator)
(base/'app').symlink_to('/srv/app')
(base/'web').symlink_to('/srv/web')
p=base/'tests/cloud_processes.py'
p.write_text(test_source)
os.environ['PYTHONPATH']=str(base)
os.environ['HC_OPS_ROOT']='/tmp/ephemeral-ops'
spin = 'import os,time\nos.nice(8)\nt=time.monotonic()+140\nwhile time.monotonic()<t: pass'
start=time.monotonic()
workers=[subprocess.Popen([sys.executable,'-I','-c',spin]) for _ in range(2)]
try:
    subprocess.run([sys.executable,'-u','-B',str(p)],check=True,timeout=390)
finally:
    for proc in workers:
        proc.terminate()
        proc.wait()
ru=resource.getrusage(resource.RUSAGE_CHILDREN)
elapsed=time.monotonic()-start
print("LAB_OK",round(elapsed,2),"seconds, mean CPU cores",round((ru.ru_utime+ru.ru_stime)/elapsed,2))
'''


def stress(baseline):
    say('ISOLATED_STRESS')
    m.capacity(1050)
    name = 'early6-load-' + secrets.token_hex(6)
    image = baseline[-1][-1]
    args = ['docker','run','--rm','-i','--name',name,'--pull=never','--network=none',
            '--cap-drop=ALL','--read-only','--no-healthcheck','--security-opt=no-new-privileges',
            '--cpus=1.65','--cpu-shares=128','--pids-limit=192','--user=10001:10001',
            '--memory=752m','--memory-swap=752m','--tmpfs','/tmp:rw,size=100m,nosuid,nodev,mode=1777',
            '--tmpfs','/data:rw,size=8m,nosuid,nodev,uid=10001,gid=10001,mode=0700',
            image,'python','-B','-u','-']
    started = time.monotonic()
    log = STATE / (name + '.log')
    floor = m.available()
    with tempfile.TemporaryFile() as payload, log.open('xb') as f:
        payload.write(bench_code().encode())
        payload.seek(0)
        process = sp.Popen(args, stdin=payload, stdout=f, stderr=sp.STDOUT)
        try:
            while process.poll() is None:
                try:
                    process.wait(timeout=8)
                except sp.TimeoutExpired:
                    floor = min(floor, m.available())
                    need(floor >= 256 and time.monotonic()-started < 430, 'load safety limit')
                    need(fleet() == baseline, 'live fleet changed during synthetic load')
                    m.health(8000)
                    m.health(18721, 'portal')
                    m.health(18722, 'stores','/stores')
        finally:
            if process.poll() is None:
                sp.run(['docker','stop','-t','3',name], timeout=20)
                process.wait(timeout=20)
    s = log.read_text(errors='replace')
    print(s[-2500:], flush=True)
    need(process.returncode == 0 and 'LAB_OK' in s and 'HTTP_OK 800 ' in s and
         'COLD_READY_SEC' in s, 'stress failed: ' + str(log))
    need(installed() == baseline, 'fleet changed')
    write('stress.json', dict(log=str(log), sampled_min_available_mib=floor))
    say('BETA6_LOAD_OK')


def new_row(expected=None):
    row, = inspect(WATCH)
    need(row['Name'] == '/' + WATCH and row['Image'] == (H / 'image').read_text().strip()
         and not row['State']['OOMKilled'] and not row['RestartCount']
         and '259200' in row['Config']['Cmd'] and row['HostConfig']['Memory']==96*1024*1024
         and (not expected or uid(row) == expected), 'new observer mismatch')
    return row


def exercise():
    base = json.loads((STATE / 'installed.json').read_text())
    need(installed() == base, 'not the original switched fleet')
    need(not out('docker','ps','-aq','--filter','name=^/'+WATCH+'$'), 'watch already exists')
    if not (STATE / 'stress.json').exists():
        stress(base)
    say('START_NEW_WATCH')
    m.report(True)
    for _ in range(30):
        row = new_row()
        healthy(row, False)
        last = out('docker','logs','--tail','1',WATCH)
        if last:
            need('异常 0 次 · 全部在线 · Cloud ' + BUILD in last, 'first sample failed')
            write('new.json', uid(row))
            print(last, flush=True)
            say('BETA6_WATCH72_RUNNING')
            return
        time.sleep(2)
    raise RuntimeError('no first sample, inspect existing observer')


def follow():
    baseline = json.loads((STATE/'installed.json').read_text())
    identity = json.loads((STATE/'new.json').read_text())
    say('MONITOR_72H')
    while True:
        row = new_row(identity)
        need(fleet()==baseline, 'fleet changed during observation')
        last = out('docker','logs','--tail','1',WATCH)
        need('异常 0 次 · 全部在线 · Cloud ' + BUILD in last, 'failed observation')
        if row['State']['Status'] == 'exited':
            duration = int(re.search(r'已观察 (\d+) 秒', last)[1])
            gap = float(re.search(r'最大间隔 ([.\d]+) 秒', last)[1])
            need(row['State']['ExitCode']==0 and duration>=259200 and gap<=120, 'bad final report')
            need(installed()==baseline,'final fleet mismatch')
            write('passed.json',dict(result='BETA6_72H_OK',watch=identity,report=last))
            print(last,flush=True)
            say('BETA6_72H_OK')
            return
        healthy(row, False)
        time.sleep(60)


def main():
    global m, u, timers, controller, day, cid_arg
    need(os.geteuid()==0 and sys.flags.isolated and sys.version_info >= (3, 11),
         'use root, python3 -I -B -u')
    os.umask(0o077)
    for k in list(os.environ):
        if k.startswith(('DOCKER_', 'COMPOSE_', 'BUILDX_', 'HC_')):
            del os.environ[k]
    os.environ['DOCKER_HOST']='unix:///var/run/docker.sock'
    action, day, cid_arg = sys.argv[1:]
    need(re.fullmatch('[0-9]{8}',day) and re.fullmatch('[a-f0-9]{12,64}',cid_arg) and
         action in ('switch','exercise','follow'), 'usage: switch|exercise|follow YYYYMMDD watcher-id')
    timers = ['harvey-cloud-022-beta6-'+s+'-'+day for s in ('auto','preflight')]
    controller = 'harvey-cloud-022-watch-'+day+'.service'
    pin()
    sys.path.insert(0, str(ARCHIVE))
    from deploy import manager as m, upgrade as u
    need(m.BUILD==BUILD and m.ROOT==BASE and BASE.resolve()==BASE and H.resolve()==H
         and BASE.stat().st_uid==0 and not BASE.stat().st_mode & 0o077 and shutil.which('ss')
         and not os.path.lexists(H/'recovery.pending'), 'check install and permissions')
    os.chdir(BASE)
    if action == 'follow':
        return follow()
    lock = os.open('/opt', os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        compile(bench_code(), '<lab>', 'exec')
        if action == 'switch':
            switch()
        exercise()
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('STOPPED', phase, type(exc).__name__, str(exc)[:360], flush=True)
        raise
         (H / 'version').read_text().strip() == m.VERSION and not os.path.lexists(m.LIVE)
         and (H / 'manifest').read_text().strip() == MANIFEST and
         (H / 'image').read_text().strip() == info['target'], 'not the selected mock build')
    m.check_image()
    m.status()
    m.ensure_original(tuple(info['mark']))
    current = fleet()
    need(current[:2] == info['personal'] and all(x[3] == info['target'] for x in current[2:]),
         'unexpected container change')
    return current

# This text goes only to the unprivileged, network=none, disposable container.
# Extend the release's seven-process test, keeping all of its existing checks.
EXTRA = r'''
            resp = await c.put(portal + "/api/settings", headers=h, json=dict(
                delay_min=0, delay_max=0, interval=0.1, channel="off"))
            resp.raise_for_status()
            n = 80
            lines = "\n".join(f"{slot}-tmp-{k:04d}" for k in range(n))
            r = await c.post(portal + "/api/cards", headers=h,
                             json={"item_id":"demo-card","lines":lines})
            require(r.raise_for_status().json()["added"] == n)
            async def send():
                start = time.monotonic()
                res = await c.post(portal + "/api/mock/event", headers=h, json=e)
                res.raise_for_status()
                latency.append((time.monotonic()-start)*1000)
            for k in range(n):
                e["order_id"] = f"stress-{k:04d}"
                await asyncio.gather(send(),send())
                async with asyncio.timeout(25):
                    while True:
                        r = await c.get(portal + "/api/dashboard",headers=h)
                        view = r.raise_for_status().json()
                        job = [j for j in view["jobs"] if j["order_id"] == e["order_id"]]
                        if job and job[0]["status"] == "sent":
                            require(len(job)==1 and job[0]["attempts"]==1)
                            break
                        await asyncio.sleep(0.25)
            require(view["stock"]==4)
            dbs = list((root / slot).rglob("store.db"))
            require(len(dbs)==1)
            import sqlite3
            con = sqlite3.connect(dbs[0].as_uri() + "?mode=ro", uri=True)
            expect = {"shared-001"} | {f"stress-{k:04d}" for k in range(n)}
            jobs = con.execute("select order_id,status,attempts from jobs").fetchall()
            cards = con.execute("select order_id from cards where status='used'").fetchall()
            require(len(cards)==len(jobs)==n+1)
            require({x[0] for x in cards}==expect=={x[0] for x in jobs if x[1:]==("sent",1)})
            require(con.execute("pragma quick_check").fetchone()==("ok",))
            con.close()
            print(slot, "verified", len(jobs), "unique shipments", len(cards), "used", flush=True)
'''


def bench_code():
    with zipfile.ZipFile(ARCHIVE) as z:
        test = z.read('tests/cloud_processes.py').decode()
        generate = z.read('deploy/generate.py').decode()
    anchor = '            require(len(d["jobs"]) == 1 and d["stock"] == 4)'
    need(test.count(anchor) == 1, 'unexpected harness')
    test = test.replace(anchor, anchor + '\n' + EXTRA).replace(
        'async def test(ports):', 'latency=[]\nasync def test(ports):')
    test = test.replace('        key = read_env("ops")', '        print("COLD_READY_SEC",round(time.monotonic()-cold,3),flush=True)\n        key = read_env("ops")')
    test = test.replace('            procs = {}','            cold=time.monotonic()\n            procs = {}')
    test += '''
            require(len(latency)==800)
            print("HTTP_OK", len(latency), "p95_ms", round(sorted(latency)[759],2),
                  "max_ms", round(max(latency),2),flush=True)
'''
    compile(test, '<seven-local>', 'exec')
    header = 'test_source=' + repr(test) + '\ngenerator=' + repr(generate) + '\n'
    return header + r'''
import os, sys, subprocess, resource, time
from pathlib import Path as P
base=P('/tmp/isolated')
base.mkdir()
(base/'tests').mkdir()
(base/'deploy').mkdir()
(base/'deploy/__init__.py').touch()
(base/'deploy/generate.py').write_text(generator)
(base/'app').symlink_to('/srv/app')
(base/'web').symlink_to('/srv/web')
p=base/'tests/cloud_processes.py'
p.write_text(test_source)
os.environ['PYTHONPATH']=str(base)
os.environ['HC_OPS_ROOT']='/tmp/ephemeral-ops'
spin = 'import os,time\nos.nice(8)\nt=time.monotonic()+140\nwhile time.monotonic()<t: pass'
start=time.monotonic()
workers=[subprocess.Popen([sys.executable,'-I','-c',spin]) for _ in range(2)]
try:
    subprocess.run([sys.executable,'-u','-B',str(p)],check=True,timeout=390)
finally:
    for proc in workers:
        proc.terminate()
        proc.wait()
ru=resource.getrusage(resource.RUSAGE_CHILDREN)
elapsed=time.monotonic()-start
print("LAB_OK",round(elapsed,2),"seconds, mean CPU cores",round((ru.ru_utime+ru.ru_stime)/elapsed,2))
'''


def stress(baseline):
    say('ISOLATED_STRESS')
    m.capacity(1050)
    name = 'early6-load-' + secrets.token_hex(6)
    image = baseline[-1][-1]
    args = ['docker','run','--rm','-i','--name',name,'--pull=never','--network=none',
            '--cap-drop=ALL','--read-only','--no-healthcheck','--security-opt=no-new-privileges',
            '--cpus=1.65','--cpu-shares=128','--pids-limit=192','--user=10001:10001',
            '--memory=752m','--memory-swap=752m','--tmpfs','/tmp:rw,size=100m,nosuid,nodev,mode=1777',
            '--tmpfs','/data:rw,size=8m,nosuid,nodev,uid=10001,gid=10001,mode=0700',
            image,'python','-B','-u','-']
    started = time.monotonic()
    log = STATE / (name + '.log')
    floor = m.available()
    with tempfile.TemporaryFile() as payload, log.open('xb') as f:
        payload.write(bench_code().encode())
        payload.seek(0)
        process = sp.Popen(args, stdin=payload, stdout=f, stderr=sp.STDOUT)
        try:
            while process.poll() is None:
                try:
                    process.wait(timeout=8)
                except sp.TimeoutExpired:
                    floor = min(floor, m.available())
                    need(floor >= 256 and time.monotonic()-started < 430, 'load safety limit')
                    need(fleet() == baseline, 'live fleet changed during synthetic load')
                    m.health(8000)
                    m.health(18721, 'portal')
                    m.health(18722, 'stores','/stores')
        finally:
            if process.poll() is None:
                sp.run(['docker','stop','-t','3',name], timeout=20)
                process.wait(timeout=20)
    s = log.read_text(errors='replace')
    print(s[-2500:], flush=True)
    need(process.returncode == 0 and 'LAB_OK' in s and 'HTTP_OK 800 ' in s and
         'COLD_READY_SEC' in s, 'stress failed: ' + str(log))
    need(installed() == baseline, 'fleet changed')
    write('stress.json', dict(log=str(log), sampled_min_available_mib=floor))
    say('BETA6_LOAD_OK')


def new_row(expected=None):
    row, = inspect(WATCH)
    need(row['Name'] == '/' + WATCH and row['Image'] == (H / 'image').read_text().strip()
         and not row['State']['OOMKilled'] and not row['RestartCount']
         and '259200' in row['Config']['Cmd'] and row['HostConfig']['Memory']==96*1024*1024
         and (not expected or uid(row) == expected), 'new observer mismatch')
    return row


def exercise():
    base = json.loads((STATE / 'installed.json').read_text())
    need(installed() == base, 'not the original switched fleet')
    need(not out('docker','ps','-aq','--filter','name=^/'+WATCH+'$'), 'watch already exists')
    if not (STATE / 'stress.json').exists():
        stress(base)
    say('START_NEW_WATCH')
    m.report(True)
    for _ in range(30):
        row = new_row()
        healthy(row, False)
        last = out('docker','logs','--tail','1',WATCH)
        if last:
            need('异常 0 次 · 全部在线 · Cloud ' + BUILD in last, 'first sample failed')
            write('new.json', uid(row))
            print(last, flush=True)
            say('BETA6_WATCH72_RUNNING')
            return
        time.sleep(2)
    raise RuntimeError('no first sample, inspect existing observer')


def follow():
    baseline = json.loads((STATE/'installed.json').read_text())
    identity = json.loads((STATE/'new.json').read_text())
    say('MONITOR_72H')
    while True:
        row = new_row(identity)
        need(fleet()==baseline, 'fleet changed during observation')
        last = out('docker','logs','--tail','1',WATCH)
        need('异常 0 次 · 全部在线 · Cloud ' + BUILD in last, 'failed observation')
        if row['State']['Status'] == 'exited':
            duration = int(re.search(r'已观察 (\d+) 秒', last)[1])
            gap = float(re.search(r'最大间隔 ([.\d]+) 秒', last)[1])
            need(row['State']['ExitCode']==0 and duration>=259200 and gap<=120, 'bad final report')
            need(installed()==baseline,'final fleet mismatch')
            write('passed.json',dict(result='BETA6_72H_OK',watch=identity,report=last))
            print(last,flush=True)
            say('BETA6_72H_OK')
            return
        healthy(row, False)
        time.sleep(60)


def main():
    global m, u, timers, controller, day, cid_arg
    need(os.geteuid()==0 and sys.flags.isolated and sys.version_info >= (3, 11),
         'use root, python3 -I -B -u')
    os.umask(0o077)
    for k in list(os.environ):
        if k.startswith(('DOCKER_', 'COMPOSE_', 'BUILDX_', 'HC_')):
            del os.environ[k]
    os.environ['DOCKER_HOST']='unix:///var/run/docker.sock'
    action, day, cid_arg = sys.argv[1:]
    need(re.fullmatch('[0-9]{8}',day) and re.fullmatch('[a-f0-9]{12,64}',cid_arg) and
         action in ('switch','exercise','follow'), 'usage: switch|exercise|follow YYYYMMDD watcher-id')
    timers = ['harvey-cloud-022-beta6-'+s+'-'+day for s in ('auto','preflight')]
    controller = 'harvey-cloud-022-watch-'+day+'.service'
    pin()
    sys.path.insert(0, str(ARCHIVE))
    from deploy import manager as m, upgrade as u
    need(m.BUILD==BUILD and m.ROOT==BASE and BASE.resolve()==BASE and H.resolve()==H
         and BASE.stat().st_uid==0 and not BASE.stat().st_mode & 0o077 and shutil.which('ss')
         and not os.path.lexists(H/'recovery.pending'), 'check install and permissions')
    os.chdir(BASE)
    if action == 'follow':
        return follow()
    lock = os.open('/opt', os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        compile(bench_code(), '<lab>', 'exec')
        if action == 'switch':
            switch()
        exercise()
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('STOPPED', phase, type(exc).__name__, str(exc)[:360], flush=True)
        raise
