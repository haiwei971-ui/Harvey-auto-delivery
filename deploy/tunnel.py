#!/usr/bin/env python3
"""Harvey Cloud 0.2.2 · 仅用于 harvey-cloud-020 的 Docker 连接器。
在 Ubuntu VPS 上按运维手册设置 HC_DOMAIN、HC_TUNNEL_ID 后，运行 python3 -I deploy/tunnel.py start
check 只读预检，status 查看连接，verify 检查公网，stop 停止本工具的连接器。
不更改原项目、Compose 配置、主机监听端口、DNS 或其他隧道。
"""

import base64
import fcntl
import getpass
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
import warnings
from pathlib import Path
from urllib import error, request

if __package__:
    from .original import discover
else:
    # The documented -I invocation does not add the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from original import discover

ID = os.environ.get("HC_TUNNEL_ID", "").lower().strip()
DOMAIN = os.environ.get("HC_DOMAIN", "").strip().lower()
URL = "https://" + DOMAIN
NET = "harveycloud020_front"
PORTAL = "harveycloud020-portal-1"
MANAGED = "harveycloud020-tunnel"
LABEL = "com.harvey.cloud.tunnel"
VERSION = "0.2.2"
IMAGE = "cloudflare/cloudflared:2026.12.2@sha256:1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4"
HOME = Path("/etc/harvey-cloud-020-tunnel")
TOKEN = HOME / "token"
UID = 65532


def check_domain(value):
    labels = value.split(".")
    return (
        len(value) <= 253
        and len(labels) > 1
        and labels[-1].isalpha()
        and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        )
        and labels[-1] not in {"invalid", "localhost", "test", "example"}
        and not any(
            value == d or value.endswith("." + d)
            for d in ("example.com", "example.org", "example.net")
        )
    )


class Problem(Exception):
    pass


def need(ok, msg):
    if not ok:
        raise Problem(msg)


def run(*args, timeout=12, optional=False):
    p = subprocess.run(
        args,
        check=False,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=timeout,
    )
    if p.returncode:
        if optional:
            return ""
        raise Problem(
            f"{args[0]} {args[1]} 未通过，退出码 {p.returncode}。未输出可能含敏感信息的原始日志。"
        )
    return (
        (p.stdout + p.stderr).strip() if args[-1] == "--version" else p.stdout.strip()
    )


def inspect(name, fmt):
    return run("docker", "container", "inspect", "-f", fmt, name)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url):
    client = request.build_opener(request.ProxyHandler({}), NoRedirect())
    client.addheaders = [("User-Agent", f"HarveyCloud-HealthCheck/{VERSION}")]
    try:
        with client.open(url, timeout=7) as res:
            return res.status, res.read(4096)
    except error.HTTPError as exc:
        with exc:
            return exc.code, b""
    except OSError as exc:
        raise Problem(
            f"{url} 暂不可达或证书未通过校验（{type(exc).__name__}）"
        ) from None


def health(base, kind=None):
    code, data = fetch(base + "/healthz")
    need(code == 200, f"{base} 健康检查返回 HTTP {code}")
    try:
        d = json.loads(data)
    except ValueError:
        raise Problem(f"{base} 未返回可识别的健康状态") from None
    need(isinstance(d, dict) and d.get("ok") is True, f"{base} 服务未就绪")
    if kind:
        need(
            d.get("service") == kind and d.get("version") == VERSION,
            f"{base} 的服务身份或版本不符，请立即核对路由",
        )


def check():
    mark = discover(
        run,
        lambda: health("http://127.0.0.1:8000"),
        Path(__file__).resolve().parents[1],
        Problem,
    )
    health("http://127.0.0.1:18721", "portal")
    health("http://127.0.0.1:18722", "ops")
    meta = json.loads(run("docker", "network", "inspect", NET))[0]
    labels = meta.get("Labels") or {}
    names = {c["Name"] for c in (meta.get("Containers") or {}).values()}
    need(
        labels.get("com.docker.compose.project") == "harveycloud020"
        and labels.get("com.docker.compose.network") == "front"
        and meta.get("Driver") == "bridge"
        and not meta.get("Internal")
        and PORTAL in names
        and names <= {PORTAL, MANAGED},
        "客户专用网络不符或有其他容器接入，停止操作",
    )
    attached = json.loads(inspect(PORTAL, "{{json .NetworkSettings.Networks}}")).get(
        NET, {}
    )
    need(
        "portal" in (attached.get("Aliases") or []) + (attached.get("DNSNames") or []),
        "客户容器缺少 portal 名称",
    )
    need(
        inspect(PORTAL, '{{index .Config.Labels "com.docker.compose.service"}}')
        == "portal",
        "客户入口的服务标签不匹配",
    )
    print("本机检查通过 · 客户入口、运营后台正常 · 客户网络已核实")
    return mark


def owned():
    names = run("docker", "ps", "-a", "--format", "{{.Names}}").splitlines()
    if MANAGED not in names:
        return ""
    value = inspect(MANAGED, '{{.Id}} {{index .Config.Labels "' + LABEL + '"}}')
    pair = value.split()
    need(
        len(pair) == 2 and pair[1] == ID and re.fullmatch("[0-9a-f]{64}", pair[0]),
        "同名容器的标识不符，未更改它",
    )
    return pair[0]


def parse(text):
    # Accept the copied dashboard line as data only. Never execute terminal input.
    pieces = re.findall(r"eyJ[A-Za-z0-9+/=_-]{60,}", text)
    need(len(pieces) == 1, "未识别到唯一令牌，请仅复制新隧道的令牌或 Docker 安装命令")
    token = pieces[0]
    try:
        obj = json.loads(base64.b64decode(token, validate=True))
        matches = str(uuid.UUID(obj["t"])) == ID and bool(obj["a"]) and bool(obj["s"])
    except (TypeError, ValueError, KeyError, AttributeError):
        matches = False
    need(matches, "令牌格式或隧道编号不符。请复制 harvey-cloud-020 对应的令牌。")
    return token


def private_input():
    need(sys.stdin.isatty() and sys.stdout.isatty(), "请在 Termius 的交互终端中运行")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        print(
            "请复制 Cloudflare 中 harvey-cloud-020 的 Docker 命令，或只复制该隧道令牌。"
        )
        print("仅从粘贴的文字中提取并核对令牌，绝不执行剪贴板中的命令。")
        return parse(getpass.getpass("请在此粘贴并回车（不回显） "))


def secure_dir():
    HOME.mkdir(mode=0o700, exist_ok=True)
    info = HOME.lstat()
    need(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and stat.S_IMODE(info.st_mode) == 0o700,
        "连接器凭据目录的权限异常，已停止",
    )


def ready(cid):
    pid = inspect(cid, "{{.State.Pid}}")
    if not pid.isdecimal() or int(pid) <= 1:
        return False
    code = run(
        "nsenter",
        "--target",
        pid,
        "--net",
        "--",
        "curl",
        "-q",
        "--noproxy",
        "*",
        "--silent",
        "--max-time",
        "2",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "http://127.0.0.1:20241/ready",
        optional=True,
    )
    return code == "200"


def verify():
    health(URL, "portal")
    status, html = fetch(URL + "/")
    need(
        status == 200 and b"Harvey Cloud" in html and b"/web/app.js" in html,
        "未识别到客户登录页，请核对 Cloudflare 的应用路由",
    )
    for path in ["/operator/stores", "/internal/seat", "/web/ops.js"]:
        need(
            fetch(URL + path)[0] == 404,
            "运营或内部路径未按预期返回 404，请先停止连接器并核对",
        )
    print("公网验证通过 · HTTPS 证书、客户入口和三个内部路径检查正常")
    print(URL)


def start():
    before = check()
    cid = owned()
    if cid:
        networks = json.loads(inspect(cid, "{{json .NetworkSettings.Networks}}"))
        need(set(networks) == {NET}, "已有连接器的网络不符，停止操作")
        if inspect(cid, "{{.State.Running}}") != "true":
            need(TOKEN.is_file(), "找不到原令牌文件")
            run("docker", "start", cid, timeout=35)
        print("已找到专属连接器，未重复创建")
    else:
        secure_dir()
        need(
            not os.path.lexists(TOKEN),
            "已有令牌文件但没有对应容器。已保留原文件，请先核查。",
        )
        print("正在拉取 Cloudflare 官方镜像，完成后才会提示粘贴。", flush=True)
        run("docker", "pull", IMAGE, timeout=240)
        image_id = run("docker", "image", "inspect", "-f", "{{.Id}}", IMAGE)
        need(re.fullmatch("sha256:[0-9a-f]{64}", image_id), "镜像标识异常")
        version = run(
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--cap-drop=ALL",
            "--read-only",
            "--memory=128m",
            "--cpus=0.20",
            image_id,
            "--version",
            timeout=30,
        )
        parts = re.search(r"\b(20\d\d)\.(\d+)\.", version)
        need(
            parts and tuple(map(int, parts.groups())) >= (2025, 4),
            "需 cloudflared 2025.4.0 或更高版本",
        )
        secret = private_input()
        need(before == check() and not owned(), "原服务或连接器状态已变化，未安装")
        fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(secret.encode("ascii"))
                file.flush()
                os.fchown(file.fileno(), UID, UID)
                os.fchmod(file.fileno(), 0o400)
            del secret
            run(
                "docker",
                "create",
                "--name",
                MANAGED,
                "--label",
                LABEL + "=" + ID,
                "--restart=unless-stopped",
                "--network",
                NET,
                "--read-only",
                "--user",
                f"{UID}:{UID}",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--memory=128m",
                "--memory-swap=128m",
                "--cpus=0.20",
                "--pids-limit=80",
                "--log-opt=max-size=2m",
                "--log-opt=max-file=2",
                "--mount",
                f"type=bind,src={TOKEN},dst=/run/harvey-token,readonly",
                image_id,
                "tunnel",
                "--no-autoupdate",
                "--metrics",
                "127.0.0.1:20241",
                "run",
                "--token-file",
                "/run/harvey-token",
                timeout=40,
            )
        except BaseException:
            if not owned():
                TOKEN.unlink(missing_ok=True)
            raise
        cid = owned()
        need(cid, "未找到刚创建的连接器")
        run("docker", "start", cid, timeout=35)
    print("正在检查 Cloudflare 连接，最长约 60 秒。", flush=True)
    end = time.monotonic() + 60
    while not ready(cid):
        need(
            time.monotonic() < end,
            "隧道尚未就绪，连接器已保留。请检查出站 7844 及 Cloudflare 状态，稍后运行 status。",
        )
        time.sleep(2)
    print("连接器已就绪 · 仅接入客户专用网络")
    need(before == check(), "原发货容器标识、启动时间或重启次数发生变化，请立即核对")
    if before:
        print("原发货容器标识、启动时间及重启次数未变")
    try:
        verify()
    except Problem as exc:
        raise Problem(
            f"{exc}。连接器已保留。若刚创建 DNS，请稍后用 verify 复查，验证前勿分发。"
        ) from None


def main():
    action = sys.argv[1:] or ["check"]
    if len(action) != 1 or action[0] not in (
        "check",
        "start",
        "status",
        "verify",
        "stop",
    ):
        print(__doc__)
        return 2
    if action[0] in ("verify", "start"):
        need(check_domain(DOMAIN), "请用 HC_DOMAIN 指定已核实的客户域名")
    if action[0] in ("start", "status", "stop"):
        need(
            re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", ID),
            "请用 HC_TUNNEL_ID 指定专用隧道编号",
        )
    if action == ["verify"]:
        verify()
        return 0
    need(
        sys.platform == "linux" and os.geteuid() == 0,
        "请在 Ubuntu VPS 的 Termius root 终端中执行",
    )
    os.umask(0o077)
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    for k in list(os.environ):
        if k.startswith(("DOCKER_", "COMPOSE_")):
            del os.environ[k]
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    need(shutil.which("docker"), "未找到 Docker")
    lock = os.open(__file__, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == ["stop"]:
            cid = owned()
            need(cid, "没有本工具的连接器")
            run("docker", "stop", "--time", "20", cid, timeout=35)
            print(
                "已停止本工具的连接器，保留凭据和 Cloudflare 配置，使用 start 可重新连接"
            )
        elif action == ["check"]:
            check()
        else:
            need(
                shutil.which("nsenter") and shutil.which("curl"),
                "请先核对 nsenter 与 curl 是否可用",
            )
            if action == ["start"]:
                start()
            else:
                check()
                cid = owned()
                need(cid, "尚未安装本工具的连接器")
                print(
                    "连接器状态及重启次数",
                    inspect(cid, "{{.State.Status}} {{.RestartCount}}"),
                )
                need(
                    ready(cid), "连接器暂未就绪，检查 Cloudflare 隧道及 VPS 的出站网络"
                )
                print("连接器已就绪")
    finally:
        os.close(lock)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        sys.exit("输入已取消或无法安全隐藏，已退出")
    except Problem as exc:
        sys.exit(f"提示 · {exc}")
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        TypeError,
        IndexError,
        KeyError,
    ) as exc:
        sys.exit(f"检查未能完成 · {type(exc).__name__} · 未显示原始数据")
