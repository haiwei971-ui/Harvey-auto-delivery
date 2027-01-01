"""CI-only beta.6 cold boot, repeated sales and Docker probe regression."""
import concurrent.futures as cf
import http.client
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import zipfile
from hashlib import sha256

ZIP = "874a082ffc540cfef8563f02e3164bad787ecd4537fb434b42fc0e4e0bd9e77d"
MANIFEST = "4dfbfa929b3eaea453ebd7e2fbf3f8c69c5e5b9a95d8704bb5f00403e16cbc2b"
BUILD = "0.2.2-beta.6"
SEATS = ["hc01", "hc02", "hc03", "hc04", "hc05"]
ALL = SEATS + ["portal", "ops"]
COUNT = 81
VERIFY = """
import sqlite3
from pathlib import Path
from contextlib import closing
paths = list(Path('/data').rglob('store.db'))
if len(paths) != 1 or paths[0].parent.name != 'mock':
    raise SystemExit('unexpected disposable database')
with closing(sqlite3.connect(paths[0].as_uri()+'?mode=ro', uri=True)) as db:
    jobs = db.execute('select order_id,status,attempts from jobs').fetchall()
    cards = db.execute("select order_id from cards where status='used'").fetchall()
    expected = {f'lab-{i:04d}' for i in range(COUNT)}
    if not (len(cards) == len(jobs) == len(expected)
            and {c[0] for c in cards} == expected
            and {j[0] for j in jobs if j[1:] == ('sent',1)} == expected
            and db.execute('pragma quick_check').fetchone() == ('ok',)):
        raise SystemExit('order, inventory or integrity mismatch')
print(len(jobs), 'shipments matched', len(cards), 'used cards')
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def api(port, path, headers=None, body=None, method=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        h = dict(headers or {})
        if body is not None:
            h["Content-Type"] = "application/json"
        connection.request(method or ("GET" if body is None else "POST"), path,
                           None if body is None else json.dumps(body).encode(), h)
        with connection.getresponse() as r:
            require(r.status == 200, f"{path} HTTP {r.status}")
            return json.loads(r.read())
    finally:
        connection.close()


def health(admin, portal):
    for port, suffix, role in [(admin, "", "ops"), (admin, "/stores", "stores"),
                               (portal, "", "portal")]:
        d = api(port, "/healthz" + suffix)
        require(d.get("ok") is True and d.get("service") == role and d.get("build") == BUILD,
                "wrong health response " + role)


def sales(seat, portal, invitation):
    headers = {"X-Workspace": seat.upper()}
    session = api(portal, "/cloud/login", headers, {
        "password": secrets.token_hex(24), "invitation": invitation})
    require(session["mock"] is True, "simulation required")
    headers["Authorization"] = "Bearer " + session["token"]
    api(portal, "/api/settings", headers,
        dict(delay_min=0, delay_max=0, interval=0.1, channel="off"), "PUT")
    before = api(portal, "/api/dashboard", headers)["stock"]
    added = api(portal, "/api/cards", headers, {
        "item_id": "demo-card", "lines": "\n".join(f"{seat}-sample-{i:04d}" for i in range(COUNT))})
    require(added["added"] == COUNT, "incorrect starting stock")

    def post(event):
        t = time.monotonic()
        api(portal, "/api/mock/event", headers, event)
        return 1000 * (time.monotonic()-t)

    samples = []
    with cf.ThreadPoolExecutor(max_workers=2) as threads:
        for i in range(COUNT):
            order = f"lab-{i:04d}"
            event = dict(kind="paid", order_id=order, buyer_id="synthetic",
                         item_id="demo-card", quantity=1)
            samples.extend(threads.map(post, (event, event)))
            end = time.monotonic() + 25
            while True:
                view = api(portal, "/api/dashboard", headers)
                job = [j for j in view["jobs"] if j["order_id"] == order]
                if job and job[0]["status"] == "sent":
                    require(len(job) == 1 and job[0]["attempts"] == 1, "duplicate job or retry")
                    break
                require(time.monotonic() < end, "delivery timeout")
                time.sleep(0.25)
    require(view["stock"] == before, "end stock mismatch")
    return samples


def exercise(root, project, cpus):
    image = project + ":candidate"
    heat = project + "-pressure"
    dc = ["docker", "compose", "-p", project, "--env-file", "/dev/null",
          "-f", "compose.ci.yml"]

    def run(*args, timeout=90):
        return subprocess.check_output(args, cwd=root, timeout=timeout, text=True).strip()

    def port(service):
        host, value = run(*dc, "port", service, "8000").rsplit(":", 1)
        require(host == "127.0.0.1", "port not restricted to loopback")
        return int(value)

    spec = (root / "compose.vps.yml").read_text()
    spec = spec.replace("image: harveycloud-beta:0.2.2", f"image: {image}\n  cpuset: '{cpus}'")
    spec = spec.replace("restart: unless-stopped", 'restart: "no"')
    for p in (18721, 18722):
        spec = spec.replace(f"127.0.0.1:{p}:8000", "127.0.0.1::8000")
    require(spec.count("127.0.0.1::8000") == 2 and image in spec, "unexpected release compose")
    (root / "compose.ci.yml").write_text(spec)
    run("docker", "build", "-q", "-t", image, ".", timeout=600)
    # Generate ephemeral keys only after the build. Do not print them or upload the tree.
    run(sys.executable, "-IB", "deploy/generate.py")
    key = next(s.split("=",1)[1] for s in (root / ".hc/ops.env").read_text().splitlines()
               if s.startswith("HC_OPERATOR="))
    run(*dc, "config", "--quiet")
    worker = "import time\nt=time.monotonic()+510\nwhile time.monotonic()<t: pass"
    burn = ("import subprocess,sys\njobs=[subprocess.Popen([sys.executable,'-I','-c',"
            + repr(worker) + "]) for _ in range(2)]\nfor p in jobs: p.wait()")
    try:
        run("docker", "run", "-d", "--name", heat, "--no-healthcheck", "--network=none",
            "--read-only", "--cap-drop=ALL", "--cpuset-cpus", cpus, "--cpus=1.5",
            "--memory=96m", "--pids-limit=12", image, "python", "-I", "-c", burn)
        start = time.monotonic()
        run(*dc, "up", "-d", "--wait", "--wait-timeout", "420", "--no-build",
            "--pull", "never", timeout=510)
        admin, portal = port("ops"), port("portal")
        health(admin, portal)
        cold = time.monotonic() - start
        print(f"Cold start incl. compose {cold:.2f}s", flush=True)
        require(cold <= 420, "cold start exceeded limit")
        ids = [run(*dc, "ps", "-q", n) for n in ALL]
        require(len(set(ids)) == 7 and all(ids), "missing container")
        token = api(admin, "/operator/login", {"Authorization": "Bearer " + key}, method="POST")["token"]
        invites = {s: api(admin, "/operator/stores/" + s.upper(),
                          {"Authorization": "Bearer " + token},
                          {"action":"invite", "label":"test-" + s})["invitation"] for s in SEATS}

        def snapshot():
            fmt = ("{{.Id}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.Health.Status}} "
                   "{{range .State.Health.Log}}{{.Start}}={{.ExitCode}} {{end}}")
            data = run("docker", "inspect", "-f", fmt, *ids).splitlines()
            require(len(data) == 7, "incomplete health response")
            probes = set()
            for cid, line in zip(ids, data):
                fields = line.split()
                require(fields[:4] == [cid, "0", "false", "healthy"], "restart, OOM or health failure")
                for item in fields[4:]:
                    stamp, code = item.rsplit("=", 1)
                    probes.add((cid, stamp, int(code)))
            return probes

        initial = snapshot()
        observed = set()
        samples = []
        t = time.monotonic()
        with cf.ThreadPoolExecutor(max_workers=5) as threads:
            jobs = [threads.submit(sales, s, portal, invites[s]) for s in SEATS]
            while True:
                done, pending = cf.wait(jobs, timeout=6)
                for j in done:
                    if j.exception():
                        j.result()
                health(admin, portal)
                observed.update(snapshot() - initial)
                require(all(code == 0 for _, _, code in observed), "probe failed under load")
                require(run("docker", "inspect", "-f", "{{.State.Running}}", heat) == "true",
                        "background pressure ended early")
                require(time.monotonic() - t < 390, "load timeout")
                if not pending:
                    break
            for j in jobs:
                samples.extend(j.result())
        counts = [sum(p[0] == cid for p in observed) for cid in ids]
        require(min(counts) > 0 and len(samples) == 2 * COUNT * len(SEATS), "missing samples")
        print(f"HTTP_OK {len(samples)} p95_ms {sorted(samples)[math.ceil(.95*len(samples))-1]:.2f}"
              f" max_ms {max(samples):.2f} elapsed_s {time.monotonic()-t:.2f}")
        print("PROBES_OK", counts)
        for s in SEATS:
            print(s, run(*dc, "exec", "-T", s, "python", "-IB", "-c",
                         f"COUNT={COUNT}\n" + VERIFY))
        snapshot()
        health(admin, portal)
        print("CLOUD_LOAD_OK 405 unique, 405 used, 810 submissions")
    finally:
        # Only the disposable CI project and its random helper. Never perform global cleanup.
        subprocess.run(["docker", "rm", "-f", heat], cwd=root, timeout=30, check=False)
        run(*dc, "down", "--volumes", "--timeout", "15", timeout=120)


def main():
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_TEMP")
            and not Path("/opt/harvey-cloud-020").exists(), "only for clean CI runners")
    for k in list(os.environ):
        if k.startswith(("DOCKER_", "COMPOSE_", "BUILDX_", "HC_")):
            del os.environ[k]
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    cores = sorted(os.sched_getaffinity(0))[:2]
    require(len(cores) == 2, "need two logical CPUs")
    project = "hc6lab" + secrets.token_hex(8)
    archive = Path("Harvey-Cloud-" + BUILD + ".zip")
    require(sha256(archive.read_bytes()).hexdigest() == ZIP, "beta.6 zip changed")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"], prefix=project) as d:
        with zipfile.ZipFile(archive) as z:
            require(sha256(z.read("SHA256SUMS")).hexdigest() == MANIFEST, "manifest changed")
            z.extractall(d)
        exercise(Path(d), project, ",".join(map(str, cores)))


if __name__ == "__main__":
    main()
