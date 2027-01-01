# Cloud 0.2.2 内测验证

GitHub Actions 的每个任务都从主分支、功能分支或拉取请求的干净检出目录构建 Cloud ZIP。工作流对照仓库内的清单核验包内每个文件，从解压目录安装依赖并执行检查。测试使用临时数据和本机回环网络，不需要闲鱼账号或服务器凭据。实际结果以对应提交的 Actions 记录为准。

| 任务 | 核查范围 |
| --- | --- |
| regression | 前端语法、合成订单验收、全部 Python 用例。额外覆盖隔离解释器中的模拟库与实单库备份、异机导出与六库恢复演练。包括订单字段冲突、回执写回失败、手工出库和自动发货竞争、库存恢复、隔离、席位回退、采样缺口及同机服务识别 |
| processes | 两个独立入口、五个独立工作区进程的 HTTP 联测，另跑 180 秒五店并发模拟，重复提交每笔订单 |
| browser | Chromium 390 和 1366 像素视口，运营和客户入口、邀请与续期、暂停与过期、模拟发货、手工出库、作废和备份 |
| polling | 2880 个模拟轮询间隔，包含网络异常、重启和重复订单 |
| realtime | 130 秒本地 HTTP 运行，检查 503 后恢复与数据完整性 |
| compose | 使用临时生成的配置校验 Compose，构建镜像，在无网络的临时容器内验证入口模块能加载 |

## 本地复现

在干净的 Linux 仓库根目录使用 Python 3.12、Node.js 和 unzip。构建过程不需要个人版、历史补丁或 Git。为防止干扰业务，不要使用生产数据目录。

```bash
set -euo pipefail
python3.12 -I cloud/build.py
tmp=$(mktemp -d)
unzip -q Harvey-Cloud-0.2.2-beta.6.zip -d "$tmp/cloud"
cmp cloud/SHA256SUMS "$tmp/cloud/SHA256SUMS"
cd "$tmp/cloud"
sha256sum --strict -c SHA256SUMS
python3.12 -m venv "$tmp/venv"
. "$tmp/venv/bin/activate"
python -m pip install -r requirements.txt
python -m pip check
export PYTHONPATH=.:tests
node --check web/app.js
node --check web/ops.js
python -B -m app.acceptance < tests/fixtures/synthetic-sales.json
python -B -m unittest discover -s tests -v
python -B tests/cloud_processes.py
python -B tests/cloud_soak.py 180
python -B tests/soak.py
REALTIME_SECONDS=130 python -B tests/realtime.py
python -m pip install 'playwright>=1.55,<2'
python -m playwright install chromium --only-shell
python -B tests/cloud_ui.py
```

修改源文件后先复核变更和打包范围，确认没有密钥、客户资料或运行数据，再从仓库根目录按已跟踪文件更新清单。新增文件须先纳入版本控制。构建不自动接受清单变化。

```bash
git ls-files -z -- .dockerignore .gitignore Dockerfile LICENSE README.md __main__.py app cloud.sh compose.https.yml compose.vps.yml deploy docs requirements.txt tests web | LC_ALL=C sort -z | xargs -0 sha256sum > cloud/SHA256SUMS
git diff -- cloud/SHA256SUMS
```

## 验证边界

部署与回滚单测使用模拟 Docker 引擎。测试不能替代 VPS 实机回退、连续 72 小时观察、移动真机验证或真实店铺的逐单验收。健康端点正常也无法证明平台登录、消息和交付持续成功。实机流程见[运维手册](operations.md)。

封闭内测没有开放注册、在线支付、跨主机故障转移或自动迁移。一个工作区对应一个卖家。客户数据卷及保管密钥同在一台服务器，不能抵御服务器管理员或主机整体失陷。请定期做异机加密备份。未完成独立安全审计和实机验收前，请限制邀请范围并避免大量真实库存。

### Docker 健康检查

镜像内的 Bash 探针固定访问容器内的 127.0.0.1 端口 8000。探针要求 HTTP 200、完整的响应体、正确的版本和构建号。改动 FastAPI 返回格式或发布版本时，应同步调整 deploy/healthcheck.sh 并运行 test_healthcheck。首次成功前的 300 秒宽限期内每 10 秒检查一次，之后每 30 秒一次。单次上限 8 秒，连续失败 3 次转为不健康。用实际部署命令核对每批 420 秒的等待上限，并验证退出或持续不健康仍会阻止切换。观察容器的检查逻辑独立。

在独立测试主机上记录冷启动时长，再在五个模拟席位同时提交订单和导出备份时，持续采集七个容器的 State.Health.Log、RestartCount 和 OOMKilled。Docker 仅保留最近几次检查，建议每 20 秒采样一次，按容器和开始时间去重。分开记录探针超时、HTTP 错误和应用未就绪。若出现异常，不要仅通过延长超时或调高 CPU 限额放行。

对五店重复提交同一模拟单号时，分别记录首次响应、入口传输重试次数和数据库最终状态。每个席位每个订单只能有一次发送尝试和一次扣卡。另行注入建连失败、看板断连、写后断连和维护响应，确认不重放可能已生效的写入。禁止在正在观察的 VPS 上运行压测。

## beta.6 发布检查

测试覆盖精确构建、无标签残留卷、恢复源完整性、快照空间保护、错峰、过期告警退出码及六库隔离。每个候选构建须分别记录模拟和混合席位的升级回退、高负载下的请求及库存一致性、两台独立主机之间的恢复结果。短测和临时目录测试都不能替代真实连续 72 小时观察。生产 WAF、异机回执、通知送达与获授权的首单均须单独验收。
