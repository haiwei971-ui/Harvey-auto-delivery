"""Monitor loopback endpoints only. Never reads business data or credentials."""

import http.client
import json
from pathlib import Path
import resource
import sys
import time

if not __package__:  # python -I /srv/app/cloud_watch.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import BUILD, VERSION


def check(port, kind="", suffix=""):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        client.request("GET", "/healthz" + suffix, headers={"Connection": "close"})
        with client.getresponse() as res:
            if res.status != 200:
                return False
            raw = res.read(2049)
            if not raw or len(raw) > 2048 or res.length:
                return False
            data = json.loads(raw)
            return (
                isinstance(data, dict) and data.get("ok") is True
                and (not kind or (data.get("service") == kind
                                  and data.get("version") == VERSION
                                  and data.get("build") == BUILD))
            )
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return False
    finally:
        client.close()


def memory():
    info = Path("/proc/self/status").read_text().splitlines()
    rss = next(int(x.split()[1]) for x in info if x.startswith("VmRSS:"))
    return f"RSS {rss} KiB · 峰值 {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss} KiB"


def watch(seconds, cohost=True):
    start = time.monotonic()
    end = start + seconds
    polls = errors = 0
    last = ""
    report = previous = start
    longest = 0
    while True:
        polls += 1
        missed = [
            key
            for key, ok in [
                ("原发货服务", not cohost or check(8000)),
                ("客户入口", check(18721, "portal")),
                ("运营入口", check(18722, "ops")),
                ("工作区", check(18722, "stores", "/stores")),
            ]
            if not ok
        ]
        now = time.monotonic()
        longest = max(longest, now - previous)
        if now - previous > 120:
            missed.append("采样间隔超限")
        previous = now
        errors += bool(missed)
        state = "、".join(missed) + " 异常" if missed else "全部在线"
        if state != last or now >= report or now >= end:
            stamp = time.strftime("%m-%d %H:%M:%S", time.gmtime(time.time() + 28800))
            print(
                f"北京时间 {stamp} · 已观察 {int(now - start)} 秒 · {polls} 次检查 · 异常 {errors} 次 · {state} · Cloud {BUILD} · 最大间隔 {longest:.1f} 秒 · {memory()}",
                flush=True,
            )
            report = now + 3600
            last = state
        if now >= end:
            break
        time.sleep(min(60, end - now))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(watch(int(sys.argv[1]), sys.argv[2:] != ["standalone"]))
