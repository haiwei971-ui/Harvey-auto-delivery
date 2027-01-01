"""Recover to a clean host in quarantine. Only release-restored may start services."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
import zipfile

from . import manager as m, upgrade
from .offhost import read_passphrase

VOLUMES = ("store1", "store2", "store3", "store4", "store5", "ops")
ISOLATE = ("docker", "run", "--rm", "--pull=never", "--network=none",
           "--security-opt=no-new-privileges", "--cap-drop=ALL", "--read-only",
           "--no-healthcheck", "--memory=896m", "--cpus=1")
MiB = 1024 * 1024


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else hashlib.sha256(stream.read()).hexdigest()


def checked_material(data, keys, digest):
    for path in (data, keys):
        m.need(not path.is_symlink() and path.is_file() and ":" not in str(path.resolve())
               and path.stat().st_uid == 0 and path.stat().st_mode & 0o077 == 0,
               "请使用 root 私有普通文件，权限 0600")
    m.need(keys.stat().st_size <= MiB and data.stat().st_size <= 128 * MiB
           and sha(data) == digest, "数据包摘要不符或超出低内存恢复限额")
    with zipfile.ZipFile(data) as z:
        total = sum(row.file_size for row in z.infolist())
        m.need(len(z.infolist()) <= 64 and total <= 128 * MiB,
               "解包量超出本机恢复限额")
    m.need(shutil.disk_usage(m.ROOT.parent).free >= 4096 * MiB + total * 5, "暂存空间不足")


def private_write(path, value):
    with path.open("x") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(value)
        out.flush()
        os.fsync(out.fileno())


def validate_image(image, package):
    # Bind the operator-pinned image to this exact package's runtime files before
    # mounting backup material. No credentials, volumes or network in this check.
    paths = {p.relative_to(package).as_posix(): sha(p)
             for folder in ("app", "web") for p in (package / folder).iterdir() if p.is_file()}
    for name in ("requirements.txt", "deploy/healthcheck.sh"):
        paths[Path(name).name] = sha(package / name)
    code = """import hashlib,json,sys
from pathlib import Path
expected=json.loads(sys.argv[1])
for name,digest in expected.items():
    p=Path('/srv')/name
    if p.is_symlink() or hashlib.sha256(p.read_bytes()).hexdigest()!=digest:sys.exit(1)
"""
    m.command(*ISOLATE, "--entrypoint=python", image, "-I", "-c", code, json.dumps(paths))


def worker(options, output, secret):
    import subprocess
    mounts = ["-v", f"{options.data.resolve()}:/in/data.zip:ro",
              "-v", f"{options.keys.resolve()}:/in/keys.hck:ro"]
    if output:
        mounts += ["-v", f"{output}:/stage"]
    code = "import sys,runpy;sys.path.insert(0,'/srv');runpy.run_module('app.restore_bundle',run_name='__main__')"
    proc = subprocess.run(
        [*ISOLATE, "--tmpfs", "/tmp:size=384m,nosuid,nodev,mode=1777", "--user=0:0",
         "-i", *mounts, "--entrypoint=python", options.image, "-I", "-c", code,
         "restore" if output else "check", "allow-stale" if options.allow_stale else "current"],
        input=secret+"\n", text=True, capture_output=True, timeout=540,
    )
    m.need(proc.returncode == 0, "恢复验证失败，请核对时间、口令、归属、数据库与磁盘。未启动任何服务")
    return json.loads(proc.stdout)


COPY = """
import hashlib,os,shutil
from pathlib import Path
src=Path('/source')
dest=Path('/data')
if any(dest.iterdir()):raise SystemExit('目标卷非空')
def tree(root):
    return {str(p.relative_to(root)):hashlib.file_digest(p.open('rb'),'sha256').hexdigest()
            for p in root.rglob('*') if p.is_file()}
os.umask(0o077)
shutil.copytree(src,dest,dirs_exist_ok=True)
if tree(src)!=tree(dest):raise SystemExit('目标卷复核失败')
os.sync()
"""


def volume_info(name, nonce, short):
    info = json.loads(m.command("docker", "volume", "inspect", name, capture=True))[0]
    labels = info["Labels"] or {}
    m.need(info["Driver"] == "local" and not info.get("Options")
           and labels.get("harvey.restore") == nonce
           and labels.get("com.docker.compose.project") == m.PROJECT
           and labels.get("com.docker.compose.volume") == short,
           "卷来源或归属不符，保持停止")
    m.need(not m.command("docker", "ps", "-aq", "--filter", "volume=" + name, capture=True),
           "恢复卷已关联其他容器，停止")


def populate(staged, image, nonce):
    for short in VOLUMES:
        name = m.PROJECT + "_" + short
        m.command("docker", "volume", "create", "--label", "harvey.restore=" + nonce,
                  "--label", "com.docker.compose.project=" + m.PROJECT,
                  "--label", "com.docker.compose.volume=" + short, name, capture=True)
        volume_info(name, nonce, short)
        source = staged / short
        for path in [source, *source.rglob("*")]:
            m.need(not path.is_symlink() and (path.is_dir() or path.is_file()), "暂存目录结构异常")
            os.chown(path, 10001, 10001)
            path.chmod(0o700 if path.is_dir() else 0o600)
        m.command(*ISOLATE, "--user=10001:10001", "-v", f"{source}:/source:ro",
                  "-v", f"{name}:/data", "--entrypoint=python", image, "-I", "-c", COPY, timeout=300)


def install_offline(archive, opt):
    mark = m.check(restore_image=opt.image)
    checked_material(opt.data, opt.keys, opt.sha256)
    with tempfile.TemporaryDirectory(dir=m.ROOT.parent, prefix="harvey-dr-") as td:
        package = Path(td) / "app"
        package.mkdir()
        manifest = upgrade.stage_archive(archive, package)
        validate_image(opt.image, package)
        secret = read_passphrase()
        summary = worker(opt, None, secret)
        print("已校验备份", json.dumps(summary, ensure_ascii=False), flush=True)
        if opt.check:
            print("只读预检通过。未安装程序、创建命名卷或启动业务。")
            return
        staged = Path(td) / "stage"
        staged.mkdir(mode=0o700)
        m.need(opt.confirm == "RESTORE-ISOLATED", "缺少隔离恢复确认")
        m.need(worker(opt, staged, secret).get("key_id") == summary["key_id"]
               and sha(opt.data) == opt.sha256, "备份在检查后发生变化")
        m.need(m.check(restore_image=opt.image) == mark, "恢复期间原业务发生变化")
        hc = staged / ".hc"
        if (hc / "live.json").exists():
            plan = json.loads((hc / "live.json").read_text())
            for seat in plan["services"].values():
                m.need(not mark or seat["environment"]["HC_RESERVED"] != "standalone",
                       "同机卖家保护标识需单独核对，禁止直接恢复")
        os.rename(hc, package / ".hc")
        hc = package / ".hc"
        nonce = secrets.token_hex(16)
        for k, v in {"build": m.BUILD, "version": m.VERSION, "image": opt.image,
                     "original-project": mark[0] if mark else "-", "manifest": manifest,
                     "recovery.pending": nonce, "recovery.source": opt.sha256}.items():
            private_write(hc / k, v)
        # No deletion on partial failure. Owned volumes remain identifiable and
        # future installations reject any leftovers, even after power loss.
        print("开始写入 6 个空卷。中断请保留现场，恢复批次", nonce, flush=True)
        populate(staged, opt.image, nonce)
        for short in VOLUMES:
            volume_info(m.PROJECT + "_" + short, nonce, short)
        m.ensure_original(mark)
        m.need(not os.path.lexists(m.ROOT), "安装目录已出现，停止")
        os.rename(package, m.ROOT)
        os.sync()
        print("RESTORED_ISOLATED · 已恢复六卷。席位已暂停，服务未启动，源端封存前禁止接管。")


def release(args):
    m.need(len(args) == 2 and args[0] == "--source-fenced" and re.fullmatch("[a-f0-9]{64}", args[1]),
           "需要 --source-fenced <已核实的备份 SHA256>")
    os.chdir(m.ROOT)
    hc = m.ROOT / ".hc"
    pending = hc / "recovery.pending"
    m.need(not pending.is_symlink() and pending.is_file() and
           (hc / "recovery.source").read_text() == args[1] and (hc / "build").read_text() == m.BUILD,
           "没有匹配的隔离恢复记录")
    mark = m.original()
    m.check_image()
    upgrade.validate_live_overlay(mark)
    nonce = pending.read_text()
    for short in VOLUMES:
        volume_info(m.PROJECT + "_" + short, nonce, short)
    m.need(m.prompt("确认原机已关停并禁止重启，卖家和备份后订单已核对，输入 SOURCE-FENCED：")
           == "SOURCE-FENCED", "保持隔离")
    m.start(mark)
    pending.rename(hc / "recovery.released")
    print("已启动受控环境。逐席位核实身份、库存与订单后再人工解除暂停。")


def manage(action, args, archive):
    if action == "backup-age":
        record = m.ROOT / ".hc/last-export"
        m.need(record.is_file(), "缺少导出成功记录")
        age = int(time.time()) - json.loads(record.read_text())["time"]
        m.need(0 <= age <= 86400, "导出超过 24 小时或时钟异常")
        print("最近一次已验证导出距今", age, "秒。异机存储回执须另行核对。")
        return
    if action == "release-restored":
        return release(args)
    m.need(archive.is_file() and zipfile.is_zipfile(archive), "请使用核实过的原始安装 ZIP")
    if action == "prepare-restore":
        m.need(not args, "prepare-restore 不接受额外参数")
        m.check()
        with tempfile.TemporaryDirectory(dir=m.ROOT.parent) as td:
            upgrade.stage_archive(archive, Path(td))
            m.command("docker", "build", "-t", m.IMAGE, td, timeout=900)
        print("恢复镜像 ID", m.command("docker", "image", "inspect", "-f", "{{.Id}}", m.IMAGE, capture=True))
        return
    parser = argparse.ArgumentParser(prog="restore-bundle", allow_abbrev=False)
    parser.add_argument("data", type=Path)
    parser.add_argument("keys", type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--allow-stale", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--confirm", choices=["RESTORE-ISOLATED"])
    install_offline(archive, parser.parse_args(args))
