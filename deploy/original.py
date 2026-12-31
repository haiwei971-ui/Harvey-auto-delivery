"""Read-only identification of the optional co-located delivery service."""

import json
import re
from pathlib import Path


def discover(run, health, root, error=RuntimeError):
    candidates = run(
        "docker",
        "ps",
        "--all",
        "--no-trunc",
        "--filter",
        "label=com.docker.compose.service=delivery",
        "--filter",
        "label=com.docker.compose.project",
        "--format",
        "{{.ID}}",
    ).splitlines()
    pin = Path(root) / ".hc/original-project"
    expected = pin.read_text().strip() if pin.is_file() else None
    if not candidates:
        # Older installations were always co-located. Missing Docker metadata
        # must never silently disable their pre-existing host checks.
        if expected not in (None, "-") or (
            expected is None and (pin.parent / "version").exists()
        ):
            raise error("无法确认原发货服务，请检查原 Compose 项目")
        return None
    if len(candidates) != 1 or not re.fullmatch("[a-f0-9]{64}", candidates[0]):
        raise error("无法唯一识别原发货服务，请核对 Compose 项目和容器")
    template = (
        "{{.Id}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Running}} "
        '{{index .Config.Labels "com.docker.compose.project"}} '
        '{{json (index .NetworkSettings.Ports "8000/tcp")}}'
    )
    row = run("docker", "inspect", "-f", template, candidates[0]).split(" ", 5)
    if (
        len(row) != 6
        or row[0] != candidates[0]
        or row[3] != "true"
        or not re.fullmatch("[a-z0-9][a-z0-9_-]*", row[4])
        or (expected is not None and expected != row[4])
        or json.loads(row[5]) != [{"HostIp": "127.0.0.1", "HostPort": "8000"}]
    ):
        raise error("原发货服务项目、状态或本机端口与预期不符")
    health()
    return (row[4], row[0], row[1], row[2])
