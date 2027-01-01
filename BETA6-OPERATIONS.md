# Harvey Cloud 0.2.2-beta.6 使用说明补充

[验收记录与回归方法](operations/README.md) · [原安装与使用说明](README.md) · [原运维手册](docs/operations.md) · [巡检源码](operations/inspect_beta6.py)

本页随开发分支维护。安装包内的 README、应用、探针、部署脚本和操作手册均保持 beta.6 原样。已有 beta.6 的机器无需重新安装或拉取代码。

## 观察期间怎么查

对任何按原手册安装的实例，可用随包命令查看已有观察记录。它不创建观察器。

```bash
sh /opt/harvey-cloud-020/cloud.sh report
```

### 本轮同机部署的一键只读巡检

适用范围为 Linux、Python 3.11+、本地 Docker 和 systemd，个人版与五个模拟席位同机，且保留本轮提前切换时的基线和 `harvey-early6.service`。在已有权限的 Termius 会话中整行执行。下载地址固定到提交，脚本在内存中核验 SHA-256 后才运行。只向 GitHub 下载公开源码，巡检结果留在终端。

```bash
curl -q -fsSL --proto '=https' --proto-redir '=https' --max-time 30 'https://raw.githubusercontent.com/haiwei971-ui/Harvey-auto-delivery/ab7fdfe21f478f0aeedcdb133ad112b29578fd44/operations/inspect_beta6.py' | python3 -IB -c 'import sys,hashlib; b=sys.stdin.buffer.read(32768); hashlib.sha256(b).hexdigest()=="0ff467b6e6cde929fbf26891fc6a17fa67b6f4a929391ddc418da2447c693571" or sys.exit("SHA-256 mismatch"); exec(compile(b,"inspect_beta6.py","exec"))'
```

已持有本仓库源码时，在仓库根目录离线执行同一工具即可。

```bash
python3 -IB operations/inspect_beta6.py
```

脚本只查询回环健康接口、本地容器、安装标记、观察记录、监测服务和系统资源。它不登录、不下单、不读取客户凭据、不写入业务卷、不重启或重排任务。隧道检查覆盖进程状态，公网连通性须另行验证。若没有本轮专用基线，请使用上面的 `report`，不要手工补造记录。

| 最后一行 | 含义和动作 |
| --- | --- |
| `OBSERVING` | 本次检查正常，继续等待。剩余时长按容器启动时间估计，最终以观察日志为准。 |
| `AWAITING_FINAL_RECORD` | 观察器已正常退出，后台监测仍在收尾。一两分钟后复查。 |
| `BETA6_72H_OK` | 观察时长、零异常、最大间隔、样本数、退出状态、同批容器和最终记录均吻合，才可登记本轮通过。 |
| `CHECK_FAILED` 或非零退出 | 保留现场，先查第一项错误。下载或文件校验失败时脚本不会运行。 |

自动化使用时请检查末行的完整标记。退出码 0 也可能表示观察仍在进行。正常时每约一分钟采样，首轮、状态变化、约每小时及结束时打印日志，短时间重复看到同一条记录是预期行为。容器内存和进程 RSS 口径不同，比较趋势时请使用同一列。

## 异常时先保留证据

```bash
systemctl show harvey-early6.service --no-pager -p ActiveState,SubState,Result,ExecMainStatus,MainPID
docker inspect --type=container -f '{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} restarts={{.RestartCount}}' harveycloud020-watch
docker logs --timestamps --tail 4 harveycloud020-watch
```

观察期间不要重跑升级、重新启动观察器、执行恢复或在 VPS 上压测。若发现异常，先记下时间、版本、异常次数和最大间隔。不要公开主机地址、完整容器 ID、密钥或业务数据。发生重启、OOM、采样中断或批次变化就单独记录，不能拼接不同批次凑满 72 小时。

## 下一次维护

正式切换前按原运维手册准备独立备份、确认可恢复性及停发和空闲窗口。当前模拟验收只覆盖测试范围。实单启用前另行验证公网入口限流、卖家通知和授权首单。仓库回归由 GitHub 托管机器执行，无需给工作流配置 VPS 凭据。
