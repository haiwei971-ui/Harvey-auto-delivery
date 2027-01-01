"""Host-side stdlib-only off-host encrypted backup and offline recovery drill."""

import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import manager as m

MIN_PASSPHRASE = 16


def read_passphrase(confirm_repeat=False):
    if sys.stdin.isatty() and sys.stdout.isatty():
        first = getpass.getpass("请输入独立密钥包保护口令（至少 16 位，不回显） ").strip()
        m.need(len(first) >= MIN_PASSPHRASE, f"保护口令至少 {MIN_PASSPHRASE} 个字符")
        if confirm_repeat:
            second = getpass.getpass("请再次输入保护口令以确认（不回显） ").strip()
            m.need(first == second, "两次输入的保护口令不一致，已取消")
        return first
    line = sys.stdin.readline().rstrip("\r\n").strip()
    m.need(len(line) >= MIN_PASSPHRASE, "请通过交互终端输入至少 16 位的密钥包口令")
    return line


CONTAINER_ENTRY = (
    "import runpy,sys;sys.path.insert(0,'/srv');"
    "runpy.run_module('app.offhost_crypto',run_name='__main__')"
)


def _run_container(args, secret_stdin="", mounts=(), env_file=None, user="0:0"):
    cmd = [
        "docker",
        "run",
        "--rm", "--pull=never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--no-healthcheck",
        "--security-opt=no-new-privileges:true",
        "--user",
        user,
        "--tmpfs",
        "/tmp:size=64m,nosuid,nodev,mode=1777",
    ]
    # Snapshot workers must not depend on EOF from an attached Docker client.
    if secret_stdin:
        cmd.append("-i")
    if env_file:
        cmd += ["--env-file", str(env_file)]
    for mount in mounts:
        cmd += ["-v", mount]
    cmd += [m.IMAGE, "python", "-I", "-c", CONTAINER_ENTRY, *args]
    proc = subprocess.run(
        cmd,
        stdin=None if secret_stdin else subprocess.DEVNULL,
        input=(secret_stdin + "\n") if secret_stdin else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
    )
    m.need(not proc.returncode, "异机备份或恢复校验未通过，请核对口令、磁盘空间与数据完整性")
    return proc.stdout.strip()


def _snapshot_volume(stage, name, args, env_file=None):
    # Each worker can see only its own volume and a fresh private output directory.
    m.command("docker", "volume", "inspect", name, capture=True)
    with tempfile.TemporaryDirectory(dir=stage.parent, prefix="hc-export-") as tmp:
        os.chown(tmp, 10001, 10001)
        _run_container(
            args, env_file=env_file, user="10001:10001",
            mounts=(f"{name}:/seat" + (":ro" if not env_file else ""), f"{tmp}:/stage"),
        )
        for src in sorted(Path(tmp).rglob("*")):
            out = stage / src.relative_to(tmp)
            m.need(not src.is_symlink(), "暂存文件路径异常")
            if src.is_dir():
                out.mkdir(mode=0o700, exist_ok=True)
            else:
                m.need(src.is_file() and not out.exists(), "暂存文件重复或异常")
                shutil.copyfile(src, out)
                out.chmod(0o600)


def export_bundle(dest_arg: str):
    """Export separated encrypted data bundle (.zip) and passphrase-sealed key file (.hck)."""
    m.check_image()
    dest = Path(dest_arg).resolve()
    m.need(
        dest != m.ROOT and m.ROOT not in dest.parents and not Path(dest_arg).is_symlink(),
        "异机备份导出目录须位于 /opt/harvey-cloud-020 之外且不能为符号链接",
    )
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    passphrase = read_passphrase(confirm_repeat=True)
    with tempfile.TemporaryDirectory(dir=m.ROOT.parent, prefix="harvey-offhost-stage-") as tmp:
        os.chmod(tmp, 0o700)
        stage = Path(tmp)
        for index, slot in enumerate(m.STORES, 1):
            vol = f"{m.PROJECT}_store{index}"
            _snapshot_volume(
                stage, vol, ["snapshot-seat", slot.upper(), "/seat", "/stage"],
                env_file=m.ROOT / ".hc" / f"{slot.upper()}.env",
            )
        _snapshot_volume(stage, f"{m.PROJECT}_ops", ["snapshot-ops", "/seat", "/stage"])
        raw = _run_container(
            ["assemble", "/install", "/stage", "/dest"],
            secret_stdin=passphrase,
            mounts=(
                f"{m.ROOT}:/install:ro",
                f"{stage}:/stage:ro",
                f"{dest}:/dest",
            ),
        )
    summary = json.loads(raw)
    bundle_file = dest / summary["bundle"]
    keys_file = dest / summary["keys"]
    # Immediately execute an offline verification drill before reporting success!
    drill = verify_bundle(str(bundle_file), str(keys_file), passphrase=passphrase, quiet=True)
    print(
        f"异机加密备份已导出并通过离线恢复演练（共校验 {drill['databases_verified']} 个数据库）：\n"
        f"  数据备份包（不含密钥）：{bundle_file}\n"
        f"  SHA-256：{summary['bundle_sha256']}\n"
        f"  独立加密密钥包：{keys_file}\n"
        f"  SHA-256：{summary['keys_sha256']}\n"
        f"  密钥集标识：{summary['key_set_id']}\n"
        "请将数据备份包与独立密钥包分别转存到两处不同的异机加密存储，再删除 VPS 上的临时导出副本。"
    )
    return summary


def verify_bundle(bundle_arg: str, keys_arg: str, *, passphrase: str = "", quiet: bool = False):
    """Run an offline decryption + SQLite integrity & business invariant recovery drill."""
    bundle = Path(bundle_arg).resolve()
    keys = Path(keys_arg).resolve()
    m.need(bundle.is_file() and not Path(bundle_arg).is_symlink(), "未找到数据备份包文件")
    m.need(keys.is_file() and not Path(keys_arg).is_symlink(), "未找到独立密钥包文件")
    secret = passphrase or read_passphrase(confirm_repeat=False)
    try:
        from app.offhost_crypto import verify_offhost_bundle
    except ImportError:
        m.need(os.geteuid() == 0 and m.ROOT.is_dir() and shutil.which("docker"),
               "请在离线 Python 环境安装安装包内 requirements.txt 所列依赖")
        m.check_image()
        raw = _run_container(
            ["verify", "/in/bundle.zip", "/in/keys.hck"],
            secret_stdin=secret,
            mounts=(
                f"{bundle}:/in/bundle.zip:ro",
                f"{keys}:/in/keys.hck:ro",
            ),
        )
        result = json.loads(raw)
    else:
        result = verify_offhost_bundle(bundle, keys, secret)
    if not quiet:
        if not result.get("authenticated_index"):
            print("旧版备份缺少认证清单，请另行核实原始 ZIP 的 SHA-256 与预期数据库数量。")
        live = "、".join(result["live_seats"]) if result["live_seats"] else "无"
        print(
            f"异机备份恢复演练通过 · 原版本 {result['installed_version']} · "
            f"密钥集 {result['key_set_id']} · 实单席位 {live} · "
            f"已离线解密并校验 {result['databases_verified']} 个业务数据库，未触碰运行容器。"
        )
    return result
