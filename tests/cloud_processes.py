"""Seven local Uvicorn processes, temporary data and loopback sockets only."""

import os, asyncio, socket, sys, secrets, subprocess, tempfile
from pathlib import Path
from contextlib import ExitStack
import httpx
from deploy.generate import generate


def spawn_inside(name):
    import uvicorn

    if name in ("ops", "portal"):
        # Substitute loopback for Compose DNS in this local test only.
        dispatch = httpx.AsyncHTTPTransport.handle_async_request

        async def mapped(self, request):
            name = request.url.host
            if name not in ("hc01", "hc02", "hc03", "hc04", "hc05"):
                raise ValueError("non-local address")
            request.url = request.url.copy_with(
                host="127.0.0.1", port=int(os.environ["LOCAL_" + name])
            )
            return await dispatch(self, request)

        httpx.AsyncHTTPTransport.handle_async_request = mapped
    target = {"ops": "app.edge:operations", "portal": "app.edge:portal"}.get(
        name, "app.worker:build"
    )
    uvicorn.run(
        target,
        fd=int(os.environ["TEST_FD"]),
        factory=True,
        log_level="error",
        proxy_headers=False,
        access_log=False,
    )


def require(ok):
    if not ok:
        raise RuntimeError("local deployment check failed")


async def test(ports):
    async with httpx.AsyncClient(trust_env=False, timeout=15) as c:

        def url(name):
            return f"http://127.0.0.1:{ports[name]}"

        admin = url("ops")
        portal = url("portal")
        async with asyncio.timeout(60):
            while True:
                try:
                    if (await c.get(admin + "/healthz/stores")).status_code == 200 and (
                        await c.get(portal + "/healthz")
                    ).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.3)
        key = read_env("ops")["HC_OPERATOR"]
        token = (
            (
                await c.post(
                    admin + "/operator/login",
                    headers={"Authorization": "Bearer " + key},
                )
            )
            .raise_for_status()
            .json()["token"]
        )
        ops = {"Authorization": "Bearer " + token}
        require(len((await c.get(admin + "/operator/stores", headers=ops)).json()) == 5)
        require(
            (await c.get(portal + "/operator/stores", headers=ops)).status_code == 404
        )

        async def activate(i):
            slot = f"HC0{i}"
            inv = (
                (
                    await c.post(
                        admin + "/operator/stores/" + slot,
                        json={"action": "invite", "label": f"test-{i}"},
                        headers=ops,
                    )
                )
                .raise_for_status()
                .json()["invitation"]
            )
            h = {"X-Workspace": slot}
            session = (
                (
                    await c.post(
                        portal + "/cloud/login",
                        headers=h,
                        json={"password": secrets.token_hex(24), "invitation": inv},
                    )
                )
                .raise_for_status()
                .json()
            )
            require(session["mock"])
            h["Authorization"] = "Bearer " + session["token"]
            require(
                (
                    await c.get(
                        portal + "/api/dashboard",
                        headers={**h, "X-Workspace": f"HC0{1 + i % 5}"},
                    )
                ).status_code
                == 401
            )
            e = {
                "kind": "paid",
                "order_id": "shared-001",
                "buyer_id": "synthetic",
                "item_id": "demo-card",
                "quantity": 1,
            }
            for _ in range(2):
                (
                    await c.post(portal + "/api/mock/event", headers=h, json=e)
                ).raise_for_status()
            async with asyncio.timeout(30):
                while True:
                    d = (
                        (await c.get(portal + "/api/dashboard", headers=h))
                        .raise_for_status()
                        .json()
                    )
                    if d["jobs"][0]["status"] == "sent":
                        break
                    await asyncio.sleep(0.6)
            require(len(d["jobs"]) == 1 and d["stock"] == 4)

        await asyncio.gather(*(activate(i) for i in range(1, 6)))
        print(
            "PASS seven processes, HTTP over loopback, 5 customer activations, inventory, duplicate delivery guards and workspace checks"
        )


def read_env(name):
    return dict(
        x.split("=", 1) for x in (root / (name + ".env")).read_text().splitlines()
    )


def stop(p):
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        spawn_inside(sys.argv[1])
    else:
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            generate(root)
            sockets = {}
            ports = {}
            for name in ("HC01", "HC02", "HC03", "HC04", "HC05", "portal", "ops"):
                s = stack.enter_context(socket.socket())
                s.bind(("127.0.0.1", 0))
                ports[name] = s.getsockname()[1]
                sockets[name] = s
            procs = {}
            for name, s in sockets.items():
                env = dict(
                    PATH=os.environ["PATH"],
                    PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                    TEST_FD=str(s.fileno()),
                )
                if name != "portal":
                    env.update(read_env(name))
                if name.startswith("HC"):
                    env["HC_ROOT"] = str(root / name)
                else:
                    env.update({"LOCAL_" + k.lower(): str(v) for k, v in ports.items()})
                p = subprocess.Popen(
                    [sys.executable, "-B", __file__, name],
                    env=env,
                    pass_fds=[s.fileno()],
                )
                stack.callback(stop, p)
                procs[name] = p
            asyncio.run(test(ports))
            for name, p in procs.items():
                row = next(
                    line
                    for line in Path(f"/proc/{p.pid}/status").read_text().splitlines()
                    if line.startswith("VmHWM:")
                )
                print(name, "peak RSS MiB", round(int(row.split()[1]) / 1024, 1))
