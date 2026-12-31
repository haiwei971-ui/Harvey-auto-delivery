"""Upgrade the 0.2.0 mock fleet in place. Never reinitialize membership or secrets."""

import hashlib
import os
import re
import tempfile
import zipfile
from pathlib import Path

from . import manager as m

# Exact distributed base configurations, with and without the v1 logo override.
OLD_CONFIGS = {
    "e911afafefe4e46d0119f2d673d1ac4f1b291056420d5daa4562e77e070f098c",
    "5731cc8dc35858d850a5442007c5908ab619dab9d90e98739508ab9958681cf0",
    "2f25008f977d13a35629ab1db308f04d34998e41aca0858fa2e7eaeb6dfb2cbe",
    "8bc328a8a120ad36574077f73b03cd6c7c1f0e35e8dbc5a43d9b8e475ed75175",
}
OLD_IMAGE = "harveycloud-beta:0.2.0"
WATCH = m.PROJECT + "-watch"


def watch_finished():
    """Check the recorded run, not wall-clock uptime. No watcher mutations."""
    state = m.command(
        "docker",
        "inspect",
        "-f",
        "{{.State.Status}} {{.State.ExitCode}} {{.RestartCount}}",
        WATCH,
        capture=True,
    )
    m.need(
        state == "exited 0 0",
        "72 小时观察尚未正常结束或曾重启。升级已停止，请用原版 report 检查",
    )
    logs = m.command("docker", "logs", "--tail", "200", WATCH, capture=True)
    # 0.2.0 records its first poll, hourly progress and the final poll.
    # Require the entire series, including its cadence, before trusting the total.
    pattern = re.compile(
        r"北京时间 \d{2}-\d{2} \d{2}:\d{2}:\d{2} · 已观察 (\d{1,6}) 秒 · "
        r"([1-9]\d{0,4}) 次检查 · 异常 0 次 · 全部在线"
    )
    previous = None
    invalid = "72 小时报告不完整、采样间隔异常或存在故障，需人工复核，未切换版本"
    for line in logs.splitlines():
        row = pattern.fullmatch(line)
        m.need(row, invalid)
        elapsed, count = map(int, row.groups())
        if previous is None:
            m.need(elapsed <= 60 and count == 1, invalid)
        else:
            seconds, samples = elapsed - previous[0], count - previous[1]
            m.need(0 < seconds <= 3750 and samples > 0, invalid)
            m.need((samples - 1) * 60 <= seconds <= samples * 75 + 1, invalid)
            m.need(seconds >= 3599 or elapsed >= 259200, invalid)
        previous = elapsed, count
    m.need(previous and 259200 <= previous[0] <= 259300, invalid)
    image = m.command("docker", "inspect", "-f", "{{.Image}}", WATCH, capture=True)
    m.need(
        image and image == Path(".hc/image").read_text().strip(),
        "观察容器与原版本镜像不符",
    )


def preflight():
    watch_finished()
    m.need(
        not Path(".env").exists() and not m.LIVE.exists() and not m.LIVE.is_symlink(),
        "只支持 0.2.0 模拟席位，实单环境须单独安排升级",
    )
    for file in (
        ".hc",
        ".hc/version",
        ".hc/image",
        "compose.vps.yml",
        ".hc/ops.env",
        *(".hc/" + s.upper() + ".env" for s in m.STORES),
    ):
        p = Path(file)
        m.need(
            not p.is_symlink() and p.exists() and p.resolve() == m.ROOT / file,
            "安装配置缺失或路径异常",
        )
    m.need(Path(".hc/version").read_text().strip() == "0.2.0", "只支持从 0.2.0 升级")
    m.need(
        hashlib.sha256(Path("compose.vps.yml").read_bytes()).hexdigest() in OLD_CONFIGS,
        "已有自定义配置，停止以保留修改",
    )
    mark = m.original()
    m.need(mark, "旧版需要核实同机原发货服务")
    m.capacity(832)
    old_id = m.command(
        "docker", "image", "inspect", "-f", "{{.Id}}", OLD_IMAGE, capture=True
    )
    m.need(
        old_id and old_id == Path(".hc/image").read_text().strip(),
        "旧版镜像不一致，无法保证回退",
    )
    for name in m.ALL:
        flags = m.command(
            "docker",
            "inspect",
            "-f",
            '{{.Image}} {{.State.Health.Status}} {{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}',
            m.PROJECT + "-" + name + "-1",
            capture=True,
        )
        expected = [old_id, "healthy"]
        if name in m.STORES:
            expected.append(m.PROJECT + "_store" + name[-1])
            env = Path(".hc", name.upper() + ".env").read_text().splitlines()
            m.need(
                "HC_SLOT=" + name.upper() in env
                and not any(
                    r.startswith(("HC_SELLER=", "HC_ALLOW_LIVE=")) for r in env
                ),
                "请核对席位配置",
            )
        m.need(flags.split() == expected, "旧工作区的镜像、状态或数据卷不匹配")
    return mark


def stage_archive(archive, stage):
    with zipfile.ZipFile(archive) as z:
        checks = {
            line[66:]: line[:64] for line in z.read("SHA256SUMS").decode().splitlines()
        }
        m.need(
            set(z.namelist()) == set(checks) | {"SHA256SUMS"}
            and len(z.namelist()) == len(checks) + 1,
            "包内清单不匹配",
        )
        for name, digest in checks.items():
            p = Path(name)
            m.need(
                not p.is_absolute()
                and ".." not in p.parts
                and p.parts[0] not in (".hc", ".env")
                and hashlib.sha256(z.read(name)).hexdigest() == digest,
                "包内文件不完整",
            )
        z.extractall(stage)
    m.need(
        (stage / "compose.vps.yml").is_file() and (stage / "Dockerfile").is_file(),
        "升级包缺少必要文件",
    )
    for path in [stage / "tests", *(stage / "tests").rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


def up():
    m.dc(
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        "180",
        "--no-build",
        "--pull",
        "never",
        "--no-deps",
        *m.ALL,
        timeout=250,
    )


def switch(stage, mark):
    # Exchange only program files and the two image markers. Preserve .hc secrets,
    # the original Compose project, all five named volumes and the tunnel.
    backup = Path(tempfile.mkdtemp(prefix="harvey-before-021-", dir=m.ROOT.parent))
    (backup / ".hc").mkdir(mode=0o700)
    entries = [p.name for p in stage.iterdir() if p.name != ".hc"] + [
        ".hc/version",
        ".hc/image",
        ".hc/original-project",
    ]
    touched = []
    started = False
    print("旧版程序保留在", backup, flush=True)
    try:
        for name in entries:
            src = m.ROOT / name
            m.need(not src.is_symlink(), "安装文件异常")
            had_old = src.exists()
            if had_old:
                os.replace(src, backup / name)
            touched.append((name, had_old))
            os.replace(stage / name, src)
        m.check_image()
        m.dc("config", "-q")
        m.ensure_original(mark)
        started = True
        up()
        m.status()
        m.ensure_original(mark)
    except BaseException:
        print("升级未完成，正在恢复旧版程序和镜像。请保留回退目录", flush=True)
        for name, had_old in reversed(touched):
            src = m.ROOT / name
            if src.exists():
                os.replace(src, stage / name)
            if had_old:
                os.replace(backup / name, src)
        if started:
            up()
        m.ensure_original(mark)
        print("已回退，运行 sh cloud.sh status 复核旧版", flush=True)
        raise


def upgrade(archive, apply):
    mark = preflight()
    if not apply:
        m.ensure_original(mark)
        print("0.2.1 升级条件检查通过，未执行升级")
        return
    with tempfile.TemporaryDirectory(dir=m.ROOT.parent, prefix="harvey-stage-") as tmp:
        stage = Path(tmp)
        stage_archive(archive, stage)
        m.command("docker", "build", "-t", m.IMAGE, str(stage), timeout=900)
        image_id = m.command(
            "docker", "image", "inspect", "-f", "{{.Id}}", m.IMAGE, capture=True
        )
        m.need(image_id, "新镜像无法核实")
        (stage / ".hc").mkdir(mode=0o700)
        (stage / ".hc/version").write_text("0.2.1\n")
        (stage / ".hc/image").write_text(image_id)
        (stage / ".hc/original-project").write_text(mark[0] + "\n")
        m.ensure_original(mark)
        watch_finished()
        switch(stage, mark)
    print("0.2.1 升级完成。请重新登录并核对席位和客户入口。原 72 小时报告保留。")
