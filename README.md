# Harvey-auto-delivery

中文单页后台，用于演示和管理闲鱼虚拟商品的分规格卡密池、一件一码、固定内容交付与关键词回复。基于 FastAPI、SQLAlchemy 2、aiosqlite 和 SQLite。适合 Linux VPS 单机、单进程、单卖家部署。MIT 许可。

**默认 `MOCK_MODE=true`。首次启动不需要闲鱼 Cookie、外部服务或前端构建。** 演示会真实扣减模拟库存、写入本地日志。如果配置了推送渠道，模拟通知也会对外发送，带有“模拟”标记。

**网页直连仍在实验阶段。** 单卖家部署可直接用自己的网页 Cookie 读取近期已售订单，无需另建网关。首次接入只读，核对账号后可选择启用自动私信与无需寄件。代码经过离线协议测试，尚未用真实账号完成交易验收。网页接口没有稳定性承诺，账号权限、响应字段或平台验证均可能影响使用。

| 模式 | 配置 | 数据目录 | 功能 |
| --- | --- | --- | --- |
| Mock | `MOCK_MODE=true` | /data/mock | 开箱演示，不访问闲鱼 |
| [网页直连](docs/goofish.md) | `MOCK_MODE=false`，两个网关变量均为空 | /data/web | Cookie 热更新、查已售、私信投递、无需寄件 |
| 自有授权网关 | `MOCK_MODE=false`，配置两个网关变量 | /data/live | 付款事件需含实付金额，支持售前回复和投递 |

**首次直连**　先完成下方部署，在 `.env` 将 `MOCK_MODE` 改成 `false`，保留两个空网关变量并执行 `docker compose up -d --build --force-recreate`。打开系统设置，确认顶部“网页直连”，输入 Cookie，点“更新并检测”。核对订单尾号后点“仅检测私信连接”。在“诊断备份”检查已售列表字段。按商品 ID 和可选 SKU ID 单独配置实付单价、平台总额单位、每单数量上限、模板和库存，再根据需要开启自动发货。仅处理开启后创建的符合条件的新订单。请阅读[覆盖范围与故障处理](docs/goofish.md)后再启用，勿向他人发送 Cookie。

## 日常操作

[逐单验收、售后核账和运行监测指南](docs/operations.md)包含可复现的模拟验收流程和报表口径。升级前建议先[备份并校验](docs/recovery.md)。

| 场景 | 操作和结果 |
| --- | --- |
| 检查协议 | 诊断备份中打开“逐单验收协议字段”，可加载演示单，或在直连只读状态对照订单详情。 |
| 处理售后 | 按订单跟踪异常、记录核查依据和已核实的累计退款。仅在本地登记，不发起平台退款或回收已用卡密。 |
| 核对收入 | 按 SKU 设定单位成本，在经营分析查看销售、退款、估算毛利和卡密消耗。 |
| 查漏单或异常 | 工作台的“需介入”只统计已收单的本地记录。直连还要查看“平台待发但本地未收单”，按尾号在平台核对。详情展示买家尾号、卡密编号、处理建议和最近 40 条状态记录。 |
| 私信已受理但平台状态不明 | 打开详情点“只读核对平台发货”。仅查近期已售列表，身份、状态和售后信息一致时更新本地结果。不会补发私信或再次提交发货。 |
| 库存不足 | 首页库存概览点“补货”，粘贴卡密或读取 UTF-8 文本。先检查文件内重复、全库重复和缺货单数，再确认入库。最终数量以写事务为准。 |
| 修改商品 | 按商品分组筛选规格，可复制为停用的新规则（不复制卡密），或批量修改最多 100 条规则的成本和低库存阈值。若另一页面先保存了修改，旧表单会被拒绝，请重新打开商品。 |
| 需要停发 | 直连开启后可在顶部停止。等待中的直连订单转人工处理。已提交的网络请求无法撤回。 |
| 排查误操作 | 系统设置显示最近 15 条管理操作。记录使用固定动作、标识和数目，导出动作仅表示请求被接受。 |

在手机底部可直接进入首页、经营、售后和商品，点“更多”打开卡密、回复、诊断或设置。网页直连仅处理订单，关键词自动回复需使用模拟或自有网关模式。

首页“启用商品库存”只计启用中的卡密规则。停用或切换成固定内容时，原有卡密仍保留。接口 `/api/dashboard` 的 `stock` 保留原库内计数，`deliverable_stock` 返回首页使用的数量。库存数并不保证订单能通过核验。

**升级旧库**　请先保留全卷、原密钥和独立发货流水。首次启动发现单商品主键的旧库时，先创建加密快照，随后在写事务内迁移。原卡密绑定保留为第 1 张，无规格规则保留原商品 ID。实单规则全部停用，等待中的实单转人工，直连自动发货关闭。请重新确认真实单价、平台金额单位和履约范围。旧记录缺少金额证据时可能显示对账差异，不能据此补发。参阅[备份与恢复](docs/recovery.md)。

### 断网后会发生什么

网页直连先暂停发货。短时读取失败会自动退避，重新核对卖家和近期订单。上次同步在 15 分钟以内、查询范围能够衔接且未被人工停止时，原先已开启的任务可以恢复。超过时限、覆盖不明或实际发送中断，自动发货保持关闭。登录失效、平台要求验证或出现协议冲突时需要人工检查。

工作台的 **只读对账** 最多查近期 100 笔平台订单。它会更新本地核对结果并拦截不再适合发送的订单，不会向平台写入或触发补发。**对账差异** 显示未解决的本地异常。平台待发货、但本地未收单的记录另列为脱敏快照。详见[断线恢复和对账边界](docs/goofish.md#断线恢复和对账边界)。

## 1. 在 Linux VPS 上启动

准备 Docker Engine、Compose v2、Git 和 OpenSSL。首次部署在干净目录中运行以下命令，先把生成的管理员令牌保存到密码管理器。已有实例请保留原 `.env` 和数据卷。

```bash
git clone https://github.com/haiwei971-ui/Harvey-auto-delivery.git
cd Harvey-auto-delivery
umask 077
test -f .env || sed "s/^ADMIN_TOKEN=.*/ADMIN_TOKEN=$(openssl rand -hex 32)/" .env.example > .env
grep '^ADMIN_TOKEN=' .env
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
```

Compose 只绑定 VPS 回环地址。用自己的电脑建立隧道，把下面的登录名和主机名替换为自己的值。

```bash
ssh -N -L 18000:127.0.0.1:8000 user@your-vps
```

打开 [本机管理后台](http://127.0.0.1:18000)，输入令牌。登录时后台签发 30 分钟有效的随机会话令牌，前端仅保存在页面内存。退出会撤销当前会话，刷新页面或服务重启后需要重新登录。若使用反向代理，请启用 HTTPS、访问控制、请求大小限制与登录限速，避免记录请求体、鉴权头或查询参数。不要把 8000 端口直接开放给公网。`/healthz` 检查数据库和后台任务是否健康。平台账号可能正在离线重连，具体状态以工作台为准。

| 变量 | 用途 |
| --- | --- |
| `ADMIN_TOKEN` | 必填，24–256 个无空格可打印 ASCII 字符。建议随机 32 字节的十六进制串 |
| `MOCK_MODE` | 默认 true。三种模式使用独立子目录 |
| `HEARTBEAT_SECONDS` | 5–600 秒，默认 30 秒。模拟掉线也可在后台立即触发 |
| `DISK_WARN_MB`、`RSS_GROWTH_MB` | 以 MiB 计，默认数据盘不足 512 时告警，常驻内存相对首次采样连续 3 次增长至少 128 时告警 |
| `DATA_DIR` | Compose 固定为 /data，本地默认 ./data |
| `DATA_KEY` | 可选 Fernet 密钥。首次启动未填写时，在当前模式数据目录生成权限 0600 的 data.key |
| `XIANYU_GATEWAY`、`GATEWAY_TOKEN` | 只有选择自有网关时才填写，直连两项都留空。只填一项会暂停 |

环境变量修改后执行 `docker compose up -d --force-recreate`。Cookie、模板、延时和通知渠道在后台保存后生效，无需重启。

### 后台访问与权限

- 浏览器通过 `POST /api/session` 换取短期令牌，`DELETE /api/session` 注销。服务端仅保留会话摘要，最多 32 个活动会话。会话可以管理配置，仍应妥善保护。
- 导出明文卡密、开启网页直连自动发货、修改已在自动发货中的直连商品时，后台要求再次输入 `ADMIN_TOKEN`。停止自动发货不要求再次输入。已有脚本仍可通过 Bearer 直接传入管理员令牌，拥有完整管理权限。
- 按服务端看到的来源地址限速。60 秒内连续 12 次错误令牌会短暂限制新的验证尝试，已有有效会话可以继续访问。代理或 NAT 可能使多个用户共享限额。反向代理应覆盖来自客户端的转发头，仅信任受控代理。
- 接口先鉴权再解析 JSON。一般写请求上限为 128 KiB，卡密导入及预览为 4 MiB，不接受压缩请求体。不要在网址中传令牌，搜索和详情接口的查询参数也可能包含订单号。

## 2. 五分钟跑通 Mock

1. 首次启动已有 `demo-card` 和 `demo-guide` 两个商品。工作台点击 **模拟新订单**，保持默认商品，记下订单号并提交。此时收单数加一，卡密仍有 5 张。
2. 经过约 3–8 秒随机等待和队列调度后，订单显示“已发送”，库存变为 4，通知中心显示“收到付款”和“库存不足”。工作台每 2.5 秒刷新。默认通知只记本地，卡密页可查看编号、订单、买家尾号及绑定时间。
3. 再次点击模拟新订单，填入刚才的订单号。系统提示重复，库存保持 4。换一个新订单号并选 `demo-guide` 可验证固定内容不扣卡。
4. 在“卡密库存”选 `demo-card`，每行输入一条测试码并导入。相同卡密在整个库内去重，已用码也不会再入库。阈值默认 5，低于阈值提醒一次，补回阈值后重新计警。按新增数量唤醒最早的缺货订单，若前一笔被拦截，后续缺货订单仍可使用剩余库存。
5. 在“自动回复”点“模拟买家消息”，试试“在吗”和“请问怎么发货”。精确匹配优先，包含匹配其次，同类按规则编号取第一条。消息按 message_id 去重，不计入今日出单数。
6. 在“系统设置”点“模拟掉线”，核实任务暂停和告警，再点“更新并检测”恢复。Mock 不需要真实 Cookie。模拟拦截只在当前进程内生效。

### 规格、件数和金额验收

1. 新建商品 `900001`，SKU `9901`，单价 `8.50` 元，上限 3 件，平台单位选“元”。发货模板填“共 {qty} 件，规格 {sku}，卡密如下 {card}”。再为同商品建 SKU `9902`，两个规格各导入不同的测试码。
2. 在 **诊断备份 → 分析脱敏样本** 选择“填入示例”再分析。示例按第一条规则应显示“字段与规则相符”。这一步不产生订单。
3. 模拟第一种规格购买 2 件，金额自动填为 `17.00`。提交后查看详情，应包含两个卡密编号，第二个规格库存不变。库存不足两张时整单等待，无部分发货。补足后再检查同一订单。
4. 更换订单号并把总额改为 `16.99` 或 `17.01`，均应拦截。填写分为平台单位时，预期值为 `1700`。真实场景务必以相同订单的平台金额为准，不自动推断元或分。
5. 每个 SKU 独立配置。无规格和有规格规则不能同时启用于同一商品。固定内容限 1 件，卡密上限可配置为 1–10 件，单次交付文本最多 4,000 个字符。多商品、混合 SKU、规格不清、议价和金额冲突不自动交付。未定价的模拟单件无规格商品可继续体验旧流程。

手机窄屏提供底部导航和带字段名的逐单列表。工作台按订单号、消息号、商品 ID 或 SKU 筛选，详情查看件数、已核实金额、预期金额与绑定编号。后台不会在详情页展示完整卡密。

**本地开发**　Linux 或 macOS，Python 3.11+，在项目根目录执行。若尚未创建 `.env`，可使用以下命令。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
umask 077
test -f .env || sed "s/^ADMIN_TOKEN=.*/ADMIN_TOKEN=$(openssl rand -hex 32)/" .env.example > .env
grep '^ADMIN_TOKEN=' .env
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

在本机访问 [http://127.0.0.1:8000](http://127.0.0.1:8000)。也可以在项目目录的第二个终端模拟付款，重复执行相同命令测试去重。

```bash
TOKEN=$(sed -n 's/^ADMIN_TOKEN=//p' .env)
curl -fsS http://127.0.0.1:8000/api/mock/event \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"paid","item_id":"demo-card","order_id":"test-001","buyer_id":"buyer-1"}'
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/dashboard
```

## 3. 架构和交付保证

| 文件 | 责任 |
| --- | --- |
| [app/main.py](app/main.py) | 应用生命周期、鉴权、管理 API、输入校验与静态页 |
| [app/security.py](app/security.py) | 会话和撤销、敏感操作确认、失败限速、请求体限制 |
| [app/config.py](app/config.py) | 环境变量及启动校验 |
| [app/terms.py](app/terms.py) | 规格、数量、金额及一致性检查 |
| [app/acceptance.py](app/acceptance.py) | 已售订单字段逐项验收和离线批量回归 |
| [app/aftercare.py](app/aftercare.py) | 售后证据、核查状态、累计退款、版本控制 |
| [app/analytics.py](app/analytics.py) | 发货日统计、按规格排行、卡密消耗与成本 |
| [app/monitor.py](app/monitor.py) | Linux 进程、磁盘和 SQLite 用量监测 |
| [app/diagnostics.py](app/diagnostics.py) | 实时结构诊断和离线样本分析 |
| [app/backup_store.py](app/backup_store.py) 与 [app/backups.py](app/backups.py) | 在线备份、加密校验、离线恢复、库存隔离 |
| [tests/test_operations.py](tests/test_operations.py) | 多件发货、诊断脱敏与备份恢复演练 |
| [app/database.py](app/database.py) | 数据模型、Fernet 加密、卡密指纹、写事务、进程锁、异常恢复 |
| [app/xianyu_client.py](app/xianyu_client.py) | 事件、心跳、拉取和投递接口，模拟与网关实现 |
| [app/goofish_client.py](app/goofish_client.py) | 直连账号绑定、订单校验、投递与发货复查 |
| [app/sold_orders.py](app/sold_orders.py) | 已售列表分页、状态、退款证据和时间格式 |
| [app/recovery.py](app/recovery.py) | 临时故障分类、重连计时和同步窗口检查 |
| [app/reconciliation.py](app/reconciliation.py) | 比对本地和平台证据，记录差异和去重提醒 |
| [app/goofish_transport.py](app/goofish_transport.py) | 网页请求、私信注册、会话与回执 |
| [app/delivery_service.py](app/delivery_service.py) | 持久队列、规则快照、限速、事务分配、确认和告警 |
| [app/notifier.py](app/notifier.py) | Telegram、Bark、企业微信和通用 Webhook |
| [web](web) | 原生 JavaScript、HTML、本地 Tailwind CSS 3.4.17 工具类和自定义样式 |
| [tests/test_recovery.py](tests/test_recovery.py) | 断网、分页错位、重启、对账和真实计时器测试 |
| [tests/test_release_guards.py](tests/test_release_guards.py) | 冲突证据、分页完整性、旧单与库存口径、批量编辑 |
| [tests/test_business.py](tests/test_business.py) | 逐单验收、售后、销售报表、资源告警与恢复 |
| [tests/realtime.py](tests/realtime.py) | 实际计时的模拟掉线恢复与资源采样 |
| [tests/soak.py](tests/soak.py) | 加速时钟下的多轮离线回归 |
| [tests/test_goofish.py](tests/test_goofish.py) | 离线验证网页直连的 HTTP、WebSocket 与异常恢复 |
| [tests/test_delivery.py](tests/test_delivery.py) | 临时真实数据库测试，外部传输使用桩对象 |

```mermaid
flowchart TD
    A[模拟、直连或网关] --> B[按事件编号去重并持久化]
    B --> C[随机延时与全局限速]
    C --> P{网页直连}
    P -->|是| V[验单、核对规则与会话、再次验单]
    V -->|通过| D{交付类型}
    V -->|不通过| J
    P -->|否| D
    D -->|卡密| E[写事务分配并绑定]
    E -->|缺货| F[等待补货]
    F --> C
    E -->|已有卡密| G[提交发送中状态]
    D -->|固定内容或回复| G
    G --> H{发送回执}
    H -->|回执和所需复查均通过| I[记录完成]
    H -->|确定未发送且可重试| C
    H -->|不确定或尝试耗尽| J[保留绑定并人工核对]
```

- 付款使用订单号作主键。回复使用保留前缀 `reply:` 加消息号。来源 ID 仅允许 1–96 个字母、数字、下划线或短横线。相同订单号如果买家、商品、规格、数量或金额不同，尚未发送的原订单也会转人工处理。相同冲突只提醒一次。今日出单按北京时间的唯一付款事件统计，包含缺货或待绑定的订单。
- 先存订单快照和到期时间，后取码。SQLite 使用 WAL、15 秒忙等待和 `BEGIN IMMEDIATE`。从对应池取齐所需卡密、改为 used、写入买家及订单号、更新发送状态和低库存通知在同一事务内完成。直连的会话核验在取码前执行，发送交付内容在事务提交后执行。卡密指纹全库唯一，每个订单号与件序号组合唯一。固定内容不读卡密池。
- 每个账号的发货和回复共用发送间隔。仅同一幂等键的明确 `not_sent` 回执允许 2、4、8 秒退避，最多 4 次尝试，保持原卡密。超时、未知回执、发送中断或重启发现 sending 均进入待核对，绝不自动补发。分布式端到端去重还依赖网关正确实现幂等和回执语义。
- **待核对**　先核对平台消息与订单。如果已经送达或人工妥善处理，点“核对后归档”。此按钮不会重发。used 仅表示已绑定，禁止回收不确定的卡。遇到数据库持续写入失败，请修复磁盘、权限或锁问题并重启，检查中断记录。
- **无规则**　创建或启用商品后在待处理列表打开详情，点“绑定并发货”。直连取码前会检查商品仍启用、模式和模板未变，发现变更转人工处理。自有网关和定价模拟单也会复核收单快照。若需要紧急停发，请停止容器。
- 固定内容模板直接保存文字和链接。卡密模板必须且只能包含一个 `{card}`。页面高亮“微信、QQ、加群、私下交易”等词并提示复核，不自动改写，不替代人工审核。

## 4. 推送与账号

在系统设置选择一个渠道，填好信息后保存，再点击“测试已保存渠道”。相同渠道留空可保留原值，切换到“仅本地记录”将清空凭据。更换目标后，尚未发送的旧通知改为本地记录。默认不对外推送。

| 渠道 | 输入 | 确认条件 |
| --- | --- | --- |
| Telegram | Bot Token 和 Chat ID | sendMessage 返回 ok=true |
| Bark | 包含设备 Key 的完整 HTTPS 地址，如 `https://api.day.app/DEVICE_KEY` | JSON code=200 |
| 企业微信 | 机器人完整 Webhook 地址，含 key | JSON errcode=0 |
| 通用 Webhook | 公网 HTTPS 地址，443 端口 | POST JSON `{"text":"…"}`，返回 2xx |

通知与发货分开处理。通知失败最多退避重试 3 次，极端情况下接收端可能看到重复告警。提醒仅包含事件摘要、商品 ID 或库存数，不包含卡密、Cookie、买家或订单号。临时断网时暂停新发送，同一轮断网只提醒一次，恢复时另发一条。登录失效、风控拦截或结构异常时停止新发送，记录告警。已有网络请求可能正在完成。核实账号后在系统设置热更新同一卖家的 Cookie 或重新检测。

## 5. 可选的自有网关合约

以下是 **本项目定义的接口**。使用前应先在隔离环境完成授权和验收。将 `MOCK_MODE=false`、`XIANYU_GATEWAY` 和 `GATEWAY_TOKEN` 配置在服务端，启动后在后台录入同一卖家的 Cookie。**网关会收到明文 Cookie 和完整交付内容，必须由自己控制，传输使用 HTTPS，禁用请求体日志。** 不要填写第三方转发站、闲鱼主页或通知 URL。两个网关变量都留空会使用独立的网页直连目录。实单环境模拟接口返回 404。

所有请求均为 POST JSON，附带 `Authorization: Bearer <GATEWAY_TOKEN>`。请求体始终带 `cookie`。其余字段和响应如下。

| 路径 | 附加请求字段 | 成功响应 |
| --- | --- | --- |
| /heartbeat | 无 | `{"status":"online"}` |
| /events | `cursor`，首次为空串 | `{"status":"ok","cursor":"c2","events":[]}`，每页至多 100 条 |
| /send | `idempotency_key`、`item_id`、`buyer_id`、`body` | `{"status":"sent","idempotency_key":"o1"}` |

网关需要验证卖家、订单归属、付款状态、取消或退款状态以及收件人。仅转发可信付款事件和买家入站消息，过滤自身回声。不可根据买家自述“已付款”发货。事件示例：

```json
[
  {"kind":"paid","item_id":"p1","sku_id":"101","quantity":2,"paid_amount":"17.00","buyer_id":"b1","order_id":"o1"},
  {"kind":"message","item_id":"p1","buyer_id":"b1","message_id":"m1","text":"有效期多久"}
]
```

实单 `paid_amount` 使用字符串，按商品配置的单位传递人民币实付总额。`sku_id` 默认空字符串，`quantity` 默认整数 1。缺少金额将阻止自动发货。网关需在最终投递时独立复核规格、数量、金额与收单事件一致。

网关须支持按游标重放，客户端每 2 秒拉取一页，事件与游标一起提交。发送前网关应复核订单仍可交付，并持久化幂等键。重复调用同一键时返回原回执。只有确实未投递且允许稍后重试时，才返回 `{"status":"not_sent","idempotency_key":"o1"}`。登录失效或风控返回 HTTP 401、403、423、429 或 JSON 状态 expired、blocked、risk。暂停后请人工排查，不要绕过拦截。

## 6. 数据、运维与测试

- 单机本地磁盘，每个模式目录仅运行一个进程。不要将同一账号放到多个数据目录运行，不建议使用网络文件系统。容器内 `/data/mock`、`/data/web` 与 `/data/live` 分离，切勿并行使用同一卖家账号。SQLite 文件为 `store.db`，应用日志为 `delivery.log`，每个日志约 2 MB，最多 4 个历史文件。
- 后台支持在线加密备份和校验，恢复只能停机执行，见[完整恢复和解除隔离步骤](docs/recovery.md)。如需备份整个数据卷，先执行 `docker compose stop delivery`，备份整个数据卷和单独保存的密钥，再执行 `docker compose start delivery`。不要使用 `docker compose down -v` 清理生产环境。恢复较旧的备份前必须核对其后的实际发货记录，以免重复分配。
- Cookie、通知凭据、模板和卡密加密保存。默认密钥和库在同一卷中，获取整卷者能够解密。上线前可在首次启动前设置独立的 `DATA_KEY`，通过安装依赖后的 `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` 生成并妥善备份。不要直接更换密钥。商品、订单号、买家 ID 等业务元数据仍在数据库内可读，按需限制访问和保留期限。
- 列表不返回原始卡密，管理员点导出会得到匹配筛选条件且未隔离的**全部明文**文本，每行一条。导出不会扣减库存。请妥善保管导出文件。导入时单次不超过 2,000 行、每行 512 字符、合计 1,024,000 字符。勿提交 .env、凭据、真实订单或导出结果。
- 在虚拟环境中执行 `python -m unittest discover -s tests -v`。测试使用临时目录，不需要真实账号。CI 检查 Python 3.11–3.13、非空测试集、前端语法及 Compose 模拟发货与重建后去重。

### 后台回归测试

可选的交互测试使用 Node.js 20+、jsdom 和临时本机服务。测试进程自行生成凭据，模拟账号与直连接口桩各执行一遍。运行后台本身不依赖 Node.js。

```bash
UI_DIR=$(mktemp -d)
npm install --prefix "$UI_DIR" --no-fund --no-audit --ignore-scripts --no-save jsdom@26.1.0
NODE_PATH="$UI_DIR/node_modules" PYTHONPATH=. python tests/run_console.py
```

CI 也会核实临时容器重建后旧会话失效、模拟订单仍然去重、卡密绑定记录仍存在。jsdom 验证表单、交互和 API，无法替代不同浏览器上的视觉验收。

### 长周期离线验证

```bash
PYTHONPATH=. python tests/soak.py
```

默认用加速时间跑 2,880 轮，每轮间隔相当于 30 秒，覆盖 24 小时的业务时间。脚本用合成的 HTTP、私信和发货响应，实际执行 SQLite 读写、断线恢复和服务重建。它检查发送内容唯一性、订单号、库存、日志增长和 SQLite 完整性。可用 `SOAK_CYCLES=120` 缩短运行。该测试无法衡量真实账号可用性、外部网络延迟或连续运行一天的内存占用。另可运行以下离线验收和真实计时测试。后者默认用时约 10 分钟，使用本地协议桩，检查服务恢复、内存变化、文件描述符和发货一致性。

```bash
python -m app.acceptance < tests/fixtures/synthetic-sales.json
PYTHONPATH=. python tests/realtime.py
```

移动端回归使用可选的 Playwright 测试依赖，临时生成模拟数据库和令牌，校验 6 种宽度、8 个页面、售后登记、经营图表、复制与批量编辑、样本分析、窄屏详情和手动备份。GitHub Actions 也会执行此项检查。已装 Chromium 时也可以直接设置 `CHROMIUM_PATH` 指向浏览器可执行文件。

```bash
python -m pip install playwright
python -m playwright install chromium --only-shell
PYTHONPATH=. python tests/viewport.py
```

## 免责声明

这是独立开源项目，与闲鱼平台无隶属关系。仅用于管理本人有权销售和交付的商品。使用前请确认平台规则、接口权限、个人信息处理和售后要求。延时、限速、关键词提示用于控制发送节奏和减少误操作，不保证避免平台限制。请先完成模拟验收和备份，实单异常由运营者人工核对处理。

[MIT License](LICENSE)
