"""Local VPS installer and lifecycle operations. No calls to the production control API."""

import fcntl
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
import tempfile
from pathlib import Path
from app import BUILD, VERSION
from .generate import generate
from .original import discover

ROOT = Path("/opt/harvey-cloud-020")
IMAGE = f"harveycloud-beta:{VERSION}"
PROJECT = "harveycloud020"
DOMAIN = os.environ.get("HC_DOMAIN", "").strip().lower()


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


STORES = tuple(f"hc0{i}" for i in range(1, 6))
ALL = (*STORES, "portal", "ops")
LIVE = Path(".hc/live.json")
NEED = 1632  # 1120 for seven containers plus 512 for the host and delivery service
HELP = """Harvey Cloud 0.2.2 · VPS 实单安全与运维增强版
  upgrade-check     只读核对 0.2.0、0.2.1 及已登记的 0.2.2 旧构建、实单席位与在途订单
  upgrade           维护模式下排空在途订单、自动加密备份并原地升级，实单保持停发
  check             只读检查原服务、系统余量与端口
  install           首次安装 5 个模拟工作区，只绑定本机端口
  status            查看健康状态、资源用量与原服务状态
  start / stop      启停内测 7 个服务，保留数据和密钥
  operator          在私密终端查看运营密钥
  trial             用 5 个模拟客户执行短测，独立临时库
  prepare-restore    空机准备受核验的恢复镜像
  restore-bundle     仅在空机执行检查或隔离恢复，详见运维手册
  release-restored   人工确认源端已封存后启动已暂停的恢复环境
  backup-age         检查最近一次导出时间，超过一天返回失败
  watch / report    后台只读观察 72 小时 / 检查观察进度
  enable-https      仅供 80、443 空闲且域名独占的服务器
  verify-https      校验域名、证书和客户入口
  stop-https        停止此包创建的 HTTPS 入口
  connect HC01      单独批准指定客户进入实单只读准备阶段
  recover HC01 ...  仅在席位停用且已备份时离线恢复，见运维手册
  export-bundle DIR 导出密钥分离的异机加密备份包与独立密钥包，并自动演练校验
  verify-bundle ... 在隔离临时环境中演练解密校验异机备份包与独立密钥包"""


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def command(*args, capture=False, timeout=120, quiet=False):
    r = subprocess.run(
        args,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.DEVNULL if quiet else None,
        text=True,
        timeout=timeout,
    )
    need(not r.returncode, f"{args[0]} 操作未完成，请检查上方信息")
    return r.stdout.strip() if capture else ""


def dc(*args, tls=False, plan=None, **kwargs):
    files = ["-f", "compose.https.yml" if tls else "compose.vps.yml"]
    overlay_path = plan if plan is not None else LIVE
    if not tls and overlay_path.is_file():
        files += ["-f", str(overlay_path)]
    return command(
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        PROJECT + ("https" if tls else ""),
        *files,
        *args,
        **kwargs,
    )


# Cover slow cold boots without weakening the running probe or accepting partial readiness.
START_WAIT = 420


def up_wait(*args):
    dc(
        "up", "-d", "--wait", "--wait-timeout", str(START_WAIT),
        "--no-build", "--pull", "never", *args,
        timeout=START_WAIT + 90,
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def health(port, expected=None, suffix=""):
    url = (
        ("https://" + DOMAIN if port == 443 else f"http://127.0.0.1:{port}")
        + "/healthz"
        + suffix
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    opener.addheaders = [("User-Agent", f"HarveyCloud-HealthCheck/{VERSION}")]
    try:
        with opener.open(url, timeout=6) as r:
            data = json.loads(r.read(2048))
            need(
                r.status == 200 and isinstance(data, dict) and data.get("ok") is True,
                "响应异常",
            )
            if expected:
                need(
                    data.get("service") == expected and data.get("version") == VERSION
                    and data.get("build") == BUILD,
                    "目标服务不匹配",
                )
    except Exception as e:
        raise RuntimeError(
            f"{url} 未通过检查（{type(e).__name__}）。保留原服务，请人工核对"
        ) from None


def original():
    return discover(
        lambda *args: command(*args, capture=True, quiet=True),
        lambda: health(8000),
        ROOT,
    )


def ensure_original(mark):
    need(original() == mark, "原服务项目、容器或重启次数发生变化，请人工复查")
    print(
        "原发货服务标识和启动状态未变" if mark else "独立 Cloud 主机检查通过",
        flush=True,
    )


def used_ports():
    p = set()
    for line in command("ss", "-H", "-lntu", capture=True).splitlines():
        port = line.split()[4].rsplit(":", 1)[-1]
        if port.isdigit():
            p.add(int(port))
    # Include mappings even if Docker's userland proxy is off.
    published = command("docker", "ps", "--format", "{{.Ports}}", capture=True)
    p.update(map(int, re.findall(r":([0-9]+)->", published)))
    return p


def free_ports(*ports):
    busy = set(ports) & used_ports()
    need(not busy, f"端口 {sorted(busy)} 已占用，未覆盖原监听")


def available():
    return (
        int(
            next(
                line.split()[1]
                for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemAvailable:")
            )
        )
        // 1024
    )


def capacity(threshold=NEED):
    data = command("docker", "info", "-f", "{{.DockerRootDir}}", capture=True)
    space = min(shutil.disk_usage(Path("/opt")).free, shutil.disk_usage(data).free) // (
        1024**2
    )
    cpu = len(os.sched_getaffinity(0))
    mem = available()
    print(
        f"CPU {cpu} 核 · 当前可用内存 {mem} MiB · 数据盘可用 {space} MiB · 本次建议至少 {threshold} MiB 可用内存"
    )
    need(
        cpu >= 2 and space >= 4096 and mem >= threshold,
        "余量不足，已停止。请保留现有自动发货，不要强制安装",
    )


def check(*, restore_image=None):
    print(f"Harvey Cloud {VERSION} · 单机只读预检", flush=True)
    need(sys.version_info >= (3, 10), "需使用 Python 3.10 或更高版本")
    version = command(
        "docker", "version", "--format", "{{.Server.Version}}", capture=True
    )
    print(
        "Docker",
        version,
        "· Compose",
        command("docker", "compose", "version", "--short", capture=True),
    )
    need(
        int(version.split(".")[0]) >= 28,
        "此包针对 Docker Engine 28 及以上版本。请勿为内测直接升级生产机",
    )
    mark = original()
    print(
        "同机发货服务已确认 · 127.0.0.1:8000"
        if mark
        else "独立 Cloud 安装，无同机发货服务"
    )
    capacity()
    busy = used_ports()
    print(
        "HTTPS 入口需要复用原代理，禁止覆盖"
        if busy & {80, 443}
        else "80、443 未见占用，仍须核对域名用途和 DNS"
    )
    free_ports(18721, 18722)
    need(
        not ROOT.exists() and not ROOT.is_symlink(),
        "已有内测目录，请检查 status 或执行 start，禁止覆盖",
    )
    for kind in ("container", "volume", "network"):
        refs = command(
            "docker",
            kind,
            "ls",
            *(["-a"] if kind == "container" else []),
            "-q",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            capture=True,
        )
        need(not refs, "发现已有内测资源，请先检查，禁止覆盖")
    owned_names = {PROJECT + "_ops", *(PROJECT + f"_store{i}" for i in range(1, 6))}
    volumes = set(command("docker", "volume", "ls", "-q", capture=True).splitlines())
    need(not owned_names.intersection(volumes), "发现同名旧数据卷，禁止替换密钥")
    if restore_image:
        need(re.fullmatch("sha256:[0-9a-f]{64}", restore_image) and
             command("docker", "image", "inspect", "-f", "{{.Id}}", IMAGE, capture=True) == restore_image,
             "恢复镜像与预期 ID 不符")
    else:
        need(not command("docker", "image", "ls", "-q", IMAGE, capture=True),
             "同名镜像已存在，停止重复初始化")
    print("预检通过，内测将使用本机 18721 和 18722。未执行安装")
    return mark


def extract(archive):
    manifest_sha = ""
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            path = Path(name)
            need(
                not path.is_absolute()
                and ".." not in path.parts
                and path.parts[0] not in {".hc", ".env"},
                "包内路径不合规",
            )
        need(z.testzip() is None, "文件不完整")
        if "SHA256SUMS" in z.namelist():
            manifest_sha = hashlib.sha256(z.read("SHA256SUMS")).hexdigest()
        ROOT.mkdir(mode=0o700)
        z.extractall(ROOT)
    os.chdir(ROOT)
    for path in Path("tests").rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    Path("tests").chmod(0o755)
    generate(".hc")
    (ROOT / ".hc/version").write_text(f"{VERSION}\n")
    (ROOT / ".hc/build").write_text(f"{BUILD}\n")
    if manifest_sha:
        (ROOT / ".hc/manifest").write_text(f"{manifest_sha}\n")


def build():
    print("仅构建独立内测镜像。不会重新构建原发货镜像", flush=True)
    command("docker", "build", "-t", IMAGE, ".", timeout=900)
    (ROOT / ".hc/image").write_text(
        command("docker", "image", "inspect", "-f", "{{.Id}}", IMAGE, capture=True)
    )
    dc("config", "-q")


def check_image():
    p = ROOT / ".hc/image"
    need(
        p.is_file()
        and p.read_text()
        == command("docker", "image", "inspect", "-f", "{{.Id}}", IMAGE, capture=True),
        "内测镜像未就绪或标识有变化，需核实",
    )
    for slot in (*[s.upper() for s in STORES], "ops"):
        need(Path(".hc", slot + ".env").is_file(), "缺少席位原始配置，禁止重新生成")


def status():
    health(18721, "portal")
    health(18722, "ops")
    health(18722, "stores", "/stores")
    ids = dc("ps", "-q", *ALL, capture=True).splitlines()
    need(len(ids) == len(ALL), "部分内测服务未运行")
    summary = command(
        "docker", "inspect", "-f", "{{.State.Health.Status}}", *ids, capture=True
    ).splitlines()
    need(summary == ["healthy"] * 7, "部分内测容器不健康")
    print("运营端、客户入口和 5 个独立工作区健康检查通过")
    return ids


def start(mark):
    check_image()
    dc("config", "-q")
    capacity()
    free_ports(18721, 18722)
    ensure_original(mark)
    try:
        up_wait(*ALL)
        status()
        ensure_original(mark)
    except BaseException:
        print("启动检查未完成，仅停止本次启动的内测项目并保留数据")
        dc("stop")
        raise
    print(
        "已就绪 · 客户 127.0.0.1:18721 · 运营 127.0.0.1:18722\n请先用 Termius 本地转发访问，公网入口需单独确认。"
    )


def overlay(current, slot, owner, seller):
    need(slot in STORES, "仅支持 HC01 到 HC05")
    for key in (seller,) if owner == "standalone" else (owner, seller):
        need(re.fullmatch("[1-9][0-9]{3,30}", key), "请填完整的数字卖家 ID")
    need(owner != seller, "禁止接入原生产卖家")
    services = current["services"]
    for name, item in services.items():
        env = item["environment"]
        need(env["HC_RESERVED"] == owner, "生产卖家保护设置不一致")
        need(env["HC_SELLER"] != seller or slot == name, "卖家已绑定其他工作区")
        need(slot != name or env["HC_SELLER"] == seller, "禁止换绑旧工作区")
    net = "egress" + slot[-1]
    services[slot] = {
        "environment": {
            "HC_RESERVED": owner,
            "HC_SELLER": seller,
            "HC_ALLOW_LIVE": "confirmed",
        },
        "networks": [net],
    }
    current["networks"][net] = {}
    return current


def prompt(text):
    need(sys.stdin.isatty() and sys.stdout.isatty(), "请在私密交互终端中操作")
    return input(text).strip()


def connect(slot):
    need(slot in STORES, "仅支持 HC01 到 HC05")
    mark = original()
    check_image()
    status()
    # Only an already activated store can be switched. No personal data is printed.
    dc(
        "exec",
        "-T",
        slot,
        "python",
        "-c",
        "import json,time,sys; d=json.load(open('/data/membership.json')); sys.exit(0 if d['password'] and d['until']>time.time() and not d['paused'] else 1)",
        quiet=True,
    )
    current = (
        json.loads(LIVE.read_text())
        if LIVE.exists()
        else {"services": {}, "networks": {}}
    )
    print("只为已激活的原客户授权。请先停止演示订单并备份。模拟数据保留在独立目录。")
    prompt("按回车开始，或 Ctrl+C 退出 ")
    owner = (
        getpass.getpass("原自动发货账号的完整数字卖家 ID（本机核对，不回显） ")
        if mark is not None
        else "standalone"
    )
    if mark is not None:
        need(owner != "standalone", "同机服务必须填写原卖家编号")
    seller = getpass.getpass("本客户授权的完整数字卖家 ID（不回显） ")
    data = overlay(current, slot, owner, seller)
    print(f"将仅重建 {slot.upper()}，授权卖家尾号 {seller[-4:]}。实单自动发货保持关闭")
    phrase = "ALLOW " + slot.upper()
    need(prompt("确认请键入 " + phrase + " ") == phrase, "已取消")
    apply_slot(slot, data, mark)


def apply_slot(slot, data, mark):
    """Only promote a validated plan. Roll back both the file and target service."""
    need(slot in STORES and not LIVE.is_symlink(), "工作区配置异常")
    old = LIVE.read_bytes() if LIVE.is_file() else None
    prior = json.loads(old)["services"].get(slot) if old is not None else None

    def switch(target):
        up_wait("--force-recreate", "--no-deps", slot)
        # Check the actual mode inside this service without printing credentials.
        code = (
            "import os,sys; e=os.environ; live=bool(e.get('HC_SELLER')); "
            "sys.exit(0 if e.get('HC_SLOT')==sys.argv[1] and "
            "live==(sys.argv[2]=='live') and (not live or e.get('HC_ALLOW_LIVE')=='confirmed') else 1)"
        )
        dc(
            "exec",
            "-T",
            slot,
            "python",
            "-c",
            code,
            slot.upper(),
            "live" if target else "mock",
            quiet=True,
        )
        status()
        ensure_original(mark)

    with tempfile.TemporaryDirectory(dir=LIVE.parent) as temp:
        candidate = Path(temp) / "candidate.json"
        candidate.write_text(json.dumps(data))
        candidate.chmod(0o600)
        dc("config", "-q", plan=candidate, quiet=True)
        if old is not None:
            previous = Path(temp) / "previous.json"
            previous.write_bytes(old)
            previous.chmod(0o600)
        ensure_original(mark)
        try:
            os.replace(candidate, LIVE)
            switch(True)
        except BaseException as failure:
            try:
                if old is None:
                    LIVE.unlink(missing_ok=True)
                else:
                    os.replace(previous, LIVE)
                switch(prior)
            except BaseException as rollback:
                raise RuntimeError(
                    "切换失败且回退未确认，请暂停该席位并核查实际容器与配置"
                ) from rollback
            raise RuntimeError("切换失败，已恢复原配置并核对目标席位") from failure


def tls():
    mark = original()
    health(18721, "portal")
    free_ports(80, 443)
    capacity(608)
    print(
        "仅限域名专用、DNS 已直达本机、无旧站点或证书冲突。不要忽略任何浏览器证书警告。"
    )
    need(prompt("确认已核对上述条件，输入完整域名 ") == DOMAIN, "已取消")
    dc("config", "-q", tls=True)
    dc(
        "run",
        "--rm",
        "--no-deps",
        "https",
        "caddy",
        "validate",
        "--config",
        "/etc/caddy/Caddyfile",
        tls=True,
        timeout=240,
    )
    free_ports(80, 443)
    dc("up", "-d", tls=True)
    ensure_original(mark)
    print("已启动独立入口，签发完成后请执行 verify-https")


def verify_tls():
    health(443, "portal")
    for path in ("/operator/stores", "/internal/seat", "/web/ops.js"):
        try:
            urllib.request.build_opener(
                urllib.request.ProxyHandler({}), NoRedirect()
            ).open(
                urllib.request.Request(
                    "https://" + DOMAIN + path,
                    headers={"User-Agent": f"HarveyCloud-HealthCheck/{VERSION}"},
                ),
                timeout=8,
            )
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
        raise RuntimeError("入口隔离检查未通过，请暂停对外开放")
    print("客户入口证书及响应正常，运营和内部路径返回 404")


def archive_watch(name):
    rows = command("docker", "ps", "-aq", "--no-trunc", "--filter",
                   f"name=^/{name}$", capture=True)
    if not rows:
        return
    need(re.fullmatch("[0-9a-f]{64}", rows), "观察容器身份不明")
    row = json.loads(command("docker", "inspect", "-f", "{{json .}}", rows, capture=True))
    args = row["Config"]["Cmd"]
    recovery_hash = "73f33db976cc91c8606d94db9f397073543fb08cf3548efc329169a91e92c544"
    recovered = (isinstance(args, list) and len(args) == 7
                 and args[:6] == ["python", "-I", "-S", "-B", "-u", "-c"]
                 and hashlib.sha256(args[-1].encode()).hexdigest() == recovery_hash
                 and (row["Config"].get("Labels") or {}).get("harvey.recovery.20270101") == recovery_hash)
    need(row["Name"] == "/" + name and row["State"]["Status"] == "exited"
         and row["State"]["Running"] is False and isinstance(args, list)
         and (recovered or ("/srv/app/cloud_watch.py" in args and "259200" in args)),
         "观察仍在进行或容器来源不明，禁止重复启动")
    root = ROOT / ".hc" / "watch-history"
    need(not root.is_symlink(), "观察存档异常")
    root.mkdir(exist_ok=True, mode=0o700)
    log = command("docker", "logs", "--tail", "5000", rows, capture=True)
    record = {k: row["State"][k] for k in ("StartedAt","FinishedAt","OOMKilled","ExitCode")}
    record.update(image=row["Image"], restarts=row["RestartCount"], log=log)
    target = root / (rows + ".json")
    if not target.exists():
        with target.open("x") as out:
            json.dump(record, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
    need(not target.is_symlink() and json.loads(target.read_text()) == record, "观察存档不一致")
    command("docker", "rename", rows, name + "-history-" + rows[:12])


def report(start_new=False):
    name = PROJECT + "-watch"
    if start_new:
        check_image()
        status()
        capacity(540)
        mark = original()
        archive_watch(name)
        command(
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--network",
            "host",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--no-healthcheck",
            "--security-opt=no-new-privileges",
            "--cpus=0.05",
            "--memory=96m",
            "--memory-swap=96m",
            "--pids-limit=16",
            "--restart=no",
            "--pull=never",
            "--log-driver=json-file",
            "--log-opt=max-size=2m",
            "--log-opt=max-file=2",
            IMAGE,
            "python",
            "-I",
            "-u",
            "/srv/app/cloud_watch.py",
            "259200",
            "cohost" if mark else "standalone",
        )
        print("已启动 72 小时只读观察，可断开 Termius。使用 report 查看")
    else:
        command(
            "docker",
            "inspect",
            "-f",
            "{{.State.Status}} / exit={{.State.ExitCode}} OOM={{.State.OOMKilled}} restarts={{.RestartCount}} image={{.Image}}",
            name,
        )
        command("docker", "logs", "--tail", "8", name)


def recover(slot, args):
    need(slot in STORES, "工作区编号有误")
    need(
        len(args) >= 2 and args[0] in ("restore", "release"),
        "参考 docs/operations.md 的恢复说明",
    )
    need(
        not dc("ps", "--status", "running", "-q", slot, capture=True),
        "先按手册暂停客户并停掉该工作区容器",
    )
    check_image()
    code = """import os,sys,secrets,runpy
os.environ['ADMIN_TOKEN']=secrets.token_urlsafe(32)
os.environ['DATA_KEY']=os.environ['HC_DATA_KEY']
os.environ['MOCK_MODE']='false' if os.environ.get('HC_SELLER') else 'true'
runpy.run_module('app.backups',run_name='__main__')
"""
    dc("run", "--no-deps", "--rm", slot, "python", "-c", code, *args)


def main():
    action, *args = sys.argv[1:] or ["help"]
    if action in ("help", "-h", "--help"):
        print(HELP)
        return
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith(("COMPOSE_", "DOCKER_", "BUILDX_")):
            del os.environ[key]
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    if action == "verify-bundle":
        from .offhost import verify_bundle

        need(len(args) == 2, "用法: verify-bundle <数据备份包.zip> <独立密钥包.hck>")
        try:
            verify_bundle(*args)
        except (ValueError, RuntimeError, OSError):
            raise
        except Exception:
            raise RuntimeError("恢复校验未通过，请核对备份、密钥包和口令") from None
        return
    need(
        os.geteuid() == 0 and sys.platform == "linux", "请在 VPS 使用 root 或 sudo 运行"
    )
    need(
        shutil.which("docker") and shutil.which("ss"),
        "需要 Docker、Compose 与 ss。未安装任何组件",
    )
    if action in ("verify-https", "enable-https"):
        need(check_domain(DOMAIN), "请用 HC_DOMAIN 指定已核实的客户域名")
        os.environ["HC_DOMAIN"] = DOMAIN
    if action == "check":
        check()
        return
    # Serialize even separate copies of the ZIP using the same parent directory.
    lock = os.open("/opt", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action in ("prepare-restore", "restore-bundle", "release-restored", "backup-age"):
            from .restore import manage
            manage(action, args, Path(sys.argv[0]).resolve())
            return
        need(not os.path.lexists(ROOT / ".hc/recovery.pending"), "目标机恢复未验收，禁止运行常规命令")
        if action == "install":
            archive = Path(sys.argv[0]).resolve()
            need(
                archive.is_file() and zipfile.is_zipfile(archive),
                "首次安装请从原始 ZIP 运行",
            )
            mark = check()
            extract(archive)
            Path(".hc/original-project").write_text((mark[0] if mark else "-") + "\n")
            build()
            start(mark)
            return
        need(
            ROOT.resolve() == ROOT
            and ROOT.is_dir()
            and ROOT.stat().st_uid == 0
            and ROOT.stat().st_mode & 0o077 == 0,
            "未找到独立安装或目录权限不安全",
        )
        archive = Path(sys.argv[0]).resolve()
        os.chdir(ROOT)
        if action in ("upgrade-check", "upgrade"):
            from .upgrade import upgrade

            need(
                archive.is_file() and zipfile.is_zipfile(archive) and not args,
                f"请从原始 {VERSION} ZIP 运行",
            )
            upgrade(archive, action == "upgrade")
            return
        need(
            not Path(".env").exists()
            and Path(".hc/version").read_text().strip() == VERSION,
            "目录或版本不匹配",
        )
        if action == "export-bundle":
            from .offhost import export_bundle

            need(len(args) == 1, "用法: sh cloud.sh export-bundle <异机导出暂存目录>")
            result = export_bundle(args[0])
            import time
            receipt = ROOT / ".hc/last-export"
            need(not receipt.is_symlink(), "导出记录路径异常")
            receipt.write_text(json.dumps({"time": int(time.time()), "sha256": result["bundle_sha256"]}))
            return
        slot = args[0].lower() if args else ""
        if action == "status":
            dc("ps")
            mark = original()
            ids = status()
            print("可用内存", available(), "MiB")
            command(
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}}  {{.CPUPerc}}  {{.MemUsage}}",
                *ids,
            )
            ensure_original(mark)
        elif action == "operator":
            need(sys.stdout.isatty(), "请使用私密终端，禁止管道和重定向")
            print(
                next(
                    x.split("=", 1)[1]
                    for x in Path(".hc/ops.env").read_text().splitlines()
                    if x.startswith("HC_OPERATOR=")
                )
            )
        elif action == "stop":
            dc("stop", timeout=300)
            print(
                "已停止内测工作区和两个入口，保留数据库与密钥。独立 HTTPS 服务请另用 stop-https"
            )
        elif action in ("start", "retry"):
            mark = original()
            need(
                not dc("ps", "--status", "running", "-q", capture=True),
                "仍有内测服务在运行，请先查看 status",
            )
            if action == "retry":
                need(not Path(".hc/image").exists(), "已有构建记录，请使用 start")
                capacity()
                build()
            start(mark)
        elif action == "connect":
            connect(slot)
        elif action == "enable-https":
            tls()
        elif action == "stop-https":
            dc("stop", tls=True)
        elif action == "verify-https":
            verify_tls()
        elif action in ("report", "watch"):
            report(action == "watch")
        elif action == "trial":
            mark = original()
            check_image()
            capacity(832)
            command(
                "docker",
                "run",
                "--network",
                "none",
                "--rm",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--no-healthcheck",
                "--security-opt=no-new-privileges",
                "--cpus=0.45",
                "--memory=320m",
                "--tmpfs",
                "/tmp:size=48m,nosuid,nodev,mode=1777",
                "-v",
                str(ROOT / "tests") + ":/tests:ro",
                "-e",
                "PYTHONPATH=/srv:/tests",
                IMAGE,
                "python",
                "-B",
                "-u",
                "/tests/cloud_soak.py",
                "30",
                timeout=180,
            )
            ensure_original(mark)
        elif action == "recover":
            recover(slot, args[1:])
        elif action in ("stop-seat", "start-seat"):
            need(slot in STORES, "工作区编号有误")
            if action == "stop-seat":
                dc("stop", slot)
            else:
                original()
                check_image()
                capacity(688)
                dc("start", slot)
        else:
            raise ValueError(HELP)
    finally:
        os.close(lock)


def run():
    try:
        main()
    except (RuntimeError, ValueError) as e:
        sys.exit(str(e))
    except BlockingIOError:
        sys.exit("当前有安装或管理操作正在进行")
    except (OSError, subprocess.SubprocessError, zipfile.BadZipFile) as e:
        sys.exit(
            f"操作未完成（{type(e).__name__}）。请核对目录、Docker 与权限。不要删除 .hc 或原数据卷"
        )
    except (EOFError, KeyboardInterrupt):
        sys.exit("已中断，请检查 status")
