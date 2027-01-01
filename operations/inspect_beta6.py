"""Offline-friendly, read-only Linux status check for the co-hosted beta.6 lab."""
import argparse
import datetime as dt
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

BUILD = "0.2.2-beta.6"
VERSION = "0.2.2"
MANIFEST = "4dfbfa929b3eaea453ebd7e2fbf3f8c69c5e5b9a95d8704bb5f00403e16cbc2b"
ROOT = Path("/opt/harvey-cloud-020")
RUN = Path("/root/harvey-early6-run")
SERVICES = ("hc01", "hc02", "hc03", "hc04", "hc05", "portal", "ops")
WATCH = "harveycloud020-watch"
PATTERN = re.compile(
    r"北京时间 \d\d-\d\d \d\d:\d\d:\d\d · 已观察 (\d+) 秒 · (\d+) 次检查 · "
    r"异常 0 次 · 全部在线 · Cloud " + re.escape(BUILD)
    + r" · 最大间隔 ([0-9.]+) 秒 · RSS (\d+) KiB · 峰值 (\d+) KiB"
)


class CheckError(Exception):
    pass


def require(ok, message):
    if not ok:
        raise CheckError(message)


def run(*args):
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin",
           "DOCKER_HOST": "unix:///var/run/docker.sock", "LC_ALL": "C.UTF-8"}
    p = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=12, text=True)
    require(p.returncode == 0, "无法查询 " + " ".join(args[:2]))
    return p.stdout.strip()


def read(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 65536,
            "缺失或不可读 " + path.name)
    return path.read_text(encoding="utf-8").strip()


def endpoint(port, service=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    try:
        c.request("GET", "/healthz/stores" if service == "stores" else "/healthz",
                  headers={"Connection": "close"})
        with c.getresponse() as r:
            require(r.status == 200, f"{port} HTTP {r.status}")
            d = json.loads(r.read(4097))
            require(d.get("ok") is True, f"{port} 健康检查失败")
            if service:
                require((d.get("service"), d.get("version"), d.get("build"))
                        == (service, VERSION, BUILD), f"{service} 服务或构建不匹配")
    finally:
        c.close()


def inspect(name, health=False):
    # Only select public lifecycle fields. Never collect Config.Env or probe output.
    fields = [".Id", ".State.StartedAt", ".RestartCount", ".Image", ".State.Status",
              ".State.OOMKilled", ".State.ExitCode"]
    if health:
        fields.append(".State.Health.Status")
    fmt = "|".join("{{" + k + "}}" for k in fields)
    parts = run("docker", "inspect", "--type=container", "-f", fmt, name).split("|")
    require(len(parts) == len(fields), "无法解析 " + name)
    cid, start, retries, image, status, oom, code = parts[:7]
    require(oom == "false" and retries == "0", name + " 出现 OOM 或重启")
    if health:
        require(parts[7] == "healthy", name + " 健康状态异常")
    if name != WATCH:
        require(status == "running", name + " 未运行")
    return [cid, start, int(retries), image], status, int(code)


def timestamp(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def observation(line, state, code, now, start):
    stamp, report = line.split(" ", 1)
    when = timestamp(stamp)
    elapsed = now - timestamp(start)
    m = PATTERN.fullmatch(report)
    require(m, "观察日志有异常、构建不符或格式不完整")
    seconds, samples, gap = int(m[1]), int(m[2]), float(m[3])
    require(0 <= gap <= 120 and samples >= 1 and seconds <= elapsed + 10
            and when >= timestamp(start) - 2 and when <= now + 10, "采样间隔或时钟异常")
    if state == "running":
        require(now - when <= 4500 and elapsed <= 259500, "日志过期或观察超时")
        return "OBSERVING", max(0, 259200 - int(elapsed)), report
    require(state == "exited" and code == 0 and 259200 <= seconds <= 259330
            and samples >= 2161 and when - timestamp(start) >= 259190,
            "观察提前退出、退出码异常或时长不足")
    return "FINISHED", 0, report


def resources():
    info = Path("/proc/meminfo").read_text().splitlines()
    mib = {x.split(":")[0]: int(x.split()[1]) // 1024 for x in info if x.startswith(
        ("MemAvailable:", "SwapTotal:", "SwapFree:"))}
    print("可用内存", mib["MemAvailable"], "MiB · Swap 已用",
          mib["SwapTotal"] - mib["SwapFree"], "MiB · /opt 剩余",
          shutil.disk_usage("/opt").free // (1024 ** 2), "MiB · 系统负载",
          " ".join(f"{v:.2f}" for v in os.getloadavg()))


def check():
    hc = ROOT / ".hc"
    require(ROOT.resolve() == ROOT and hc.resolve() == hc, "安装路径异常")
    require(read(hc / "version") == VERSION and read(hc / "build") == BUILD
            and read(hc / "manifest") == MANIFEST, "版本、构建或清单标记不符")
    image = read(hc / "image")
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "镜像标记无效")
    print("北京时间", time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time()+28800)), BUILD)
    resources()
    for port, service in [(8000, None), (18721, "portal"), (18722, "ops"), (18722, "stores")]:
        endpoint(port, service)
    names = ["harvey-web-delivery-1", "harveycloud020-tunnel"]
    names.extend("harveycloud020-" + s + "-1" for s in SERVICES)
    rows = [inspect(n, i != 1)[0] for i, n in enumerate(names)]
    require(all(r[3] == image for r in rows[2:]), "Cloud 运行镜像与安装标记不符")
    require(rows == json.loads(read(RUN / "installed.json")), "容器与升级后基线不符")
    print("个人版、七个 Cloud 容器健康，隧道进程在运行，容器身份与启动记录一致")
    watcher, state, code = inspect(WATCH)
    require(watcher[3] == image and watcher == json.loads(read(RUN / "new.json")),
            "观察批次或镜像不符")
    line = run("docker", "logs", "--timestamps", "--tail", "1", WATCH)
    result, remain, report = observation(line, state, code, time.time(), watcher[1])
    print(report)
    if state == "running":
        print("观察器", run("docker", "stats", "--no-stream", "--format",
                            "{{.MemUsage}} CPU={{.CPUPerc}}", WATCH))
        print(f"按启动时间估计剩余 {remain//3600} 小时 {remain%3600//60} 分 {remain%60} 秒")
    unit = dict(x.split("=", 1) for x in run(
        "systemctl", "show", "harvey-early6.service", "--no-pager",
        "-p", "ActiveState,SubState,Result,ExecMainStatus,MainPID").splitlines() if "=" in x)
    print("监测服务", unit.get("ActiveState"), unit.get("SubState"), unit.get("Result"))
    require(unit.get("ActiveState") == "active" and unit.get("Result") == "success",
            "监测服务未运行或已失败")
    if result == "OBSERVING" or unit.get("SubState") == "running":
        require(unit.get("SubState") == "running" and int(unit["MainPID"]) > 0,
                "监测进程缺失")
        print("OBSERVING" if result == "OBSERVING" else "AWAITING_FINAL_RECORD")
        return
    require(unit.get("SubState") == "exited" and unit.get("ExecMainStatus") == "0",
            "监测服务结束状态异常")
    final = json.loads(read(RUN / "passed.json"))
    require(final == {"result": "BETA6_72H_OK", "watch": watcher, "report": report},
            "缺失本批次最终验收记录或报告不一致")
    print("BETA6_72H_OK")


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        check()
    except CheckError as exc:
        sys.exit("CHECK_FAILED · " + str(exc))
    except Exception as exc:
        sys.exit("CHECK_FAILED · 数据缺失或查询失败 · " + type(exc).__name__)
