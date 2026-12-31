"""Report local liveness only. No credentials, store data or writes."""

import json
import sys
import time
import urllib.request


VERSION = "0.2.2"


class LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def check(port, kind="", suffix=""):
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), LocalOnly()
        )
        with opener.open(f"http://127.0.0.1:{port}/healthz{suffix}", timeout=8) as res:
            data = json.loads(res.read(2048))
            return (
                res.status == 200
                and data.get("ok") is True
                and (
                    not kind
                    or (data.get("service") == kind and data.get("version") == VERSION)
                )
            )
    except Exception:
        return False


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
                f"北京时间 {stamp} · 已观察 {int(now - start)} 秒 · {polls} 次检查 · 异常 {errors} 次 · {state} · Cloud {VERSION} · 最大间隔 {longest:.1f} 秒",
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
