# V1.3 云端控制服务与本机工作台

项目保留原单机启动方式。云端仅运行 Go、独立 PostgreSQL 16 和 Redis，复用 DocPilot 的监控。工作台离线时，Go 保存已匹配告警、恢复和派发，按原 ID 退避重试。控制库写入失败时 HTTP 503，需和上游逐项核对。监控恢复后仍需业务验证和人工结案。

## 从隔离冒烟开始

在仓库根目录准备 Python 3.12 依赖、前端构建、OpenSSH 客户端、Docker Compose v2，以及本地 postgres:16-alpine、redis:8.2.10-alpine、prom/prometheus:v3.14.0。先检查路由和已有 Docker 网络，10.253.113.0/28 有冲突就停。所有场景串行执行。演练端口随机绑定回环，私有材料临时生成，输出保存在 output/opspilot-v13-*/。不要向脚本传入生产工作树、私有镜像或生产配置。

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build
docker build -t opspilot-v13-control:lab control
docker build -t opspilot-v13-ssh:lab deploy/cloud/lab
.\.venv\Scripts\python.exe scripts/rehearse_v13.py
.\.venv\Scripts\python.exe scripts/rehearse_v13.py --extended --browser
```

- 默认检查 Go 预检、三个转发、越界 SSH 目标、4 条规则和恢复先到，再打开 300 秒双积压策略。预期 22 条触发与 2 条恢复归为一个事件，确认 1 张主工单，自动诊断 0 次。
- 扩展场景调用隔离后端注入的脚本模型，校验发布证据、断线结案、错误配置回退、Redis 断连和两库恢复。加 --browser 需 Python Playwright 和 Chrome、Edge 或 Playwright Chromium。浏览器核查报告，启动与结案走工作台 API。丢回执、重启续派另跑 scripts/rehearse_v12.py --scenario T08 --seed 42。
- 真实业务演练加 --docpilot <含接入补丁的独立 DocPilot 根目录>，另需 prom/alertmanager:v0.34.1 及 dp020-local:api-web。后者只提供 Python 环境，可用 DocPilot 的 deploy/docker/Dockerfile.api 从该树构建，确认标签空闲再建。演练只读挂载该树的应用、迁移及合成合同辅助代码。使用词法模式、隔离身份和本地 DocumentWorker，跳过完整身份平台、外部模型和消息中间件。等待真实抓取、规则持续时间和通知，预计约 10 分钟。演练容器独立限制业务库停机最多 160 秒。断开工作台后先停业务库，恢复后再入队合成 PDF，暂缓消费，待积压规则触发再恢复隧道和消费。核对原 ID、派发与工单提交时间，用脚本模型诊断数据库故障工单并根据独立停库记录和业务样本结案。加 --browser 从告警中心打开同一工单，加 --extended 继续复核事件与两库恢复。
- 对同一工作树另加 --labels，用两个合成依赖验证真实 Prometheus 标签改写和 Alertmanager 指纹。此轮不启动业务库。四规则回放与真实故障分开记录。只有实际执行的子集可据 summary.json 判定。中断时按本轮随机项目名与容器标签核对资源，禁止清理其他项目。

## 云端准备

首次安装、配置迁移和正式接入均需单独批准。先确认 Linux 主机版本、资源余量、专网路由、镜像可拉取及 SSH 权限。使用受保护的 root 目录 /opt/opspilot 存放本目录的受信文件，/etc/opspilot 存放专用材料，权限 0700。下列示例只适用于全新隔离主机。

```sh
cd /opt/opspilot
python3 prepare.py /etc/opspilot
docker network create --driver bridge --internal --subnet 10.253.113.0/28 --gateway 10.253.113.1 opspilot-monitor
docker network inspect opspilot-monitor
# 路由、事件、命名空间及材料核对无误后，仅首次由 root 创建只读快照。
python3 -I /opt/opspilot/release.py --freeze
export PRIVATE_DIR=/etc/opspilot/frozen
export CONTROL_IMAGE='ghcr.io/heresy0/opspilot-control@sha256:<已批准摘要>'
docker pull "$CONTROL_IMAGE"
dc() { docker compose -p opspilot-cloud --env-file "$PRIVATE_DIR/cloud.env" -f "$PRIVATE_DIR/compose.yaml" "$@"; }
dc config --quiet
dc run --rm --no-deps control --check-config
dc up -d --wait postgres redis
dc up -d --no-deps --wait control
```

准备程序拒绝覆盖，生成独立口令、只允许观察桶的 Redis ACL 和 staging 示例。专网只接 Go .2、Prometheus .3、Alertmanager .4。核对 internal、网关、成员、宿主机直达和别名 opspilot-control。两个数据服务只在本项目 data 网络，无宿主机发布端口。Redis 可独立失效，Go 依赖控制库就绪。默认 observe 和事件 off，故障持续时按受控配置变更将 HOTSPOT_MODE 改为 off 并单独重建 Go。禁止生产 enforce。只输出 dc config --quiet，完整配置含密钥。

生产另建身份和材料，修改路由、登记和标签的环境、实际版本、来源和 owner，保持双端 routes.json 字节一致，使用 docpilot-prod 替换 cloud.env 与 redis.acl 中的 docpilot-lab 命名空间。首次接入先限一条规则，再逐条扩大。不要启用测试归组。版本升级保留兼容的 previous_versions 并核对未决任务，发布通知不会改登记。若不同故障域无法区分，继续单独派发。

| 接收端 | 交付材料 |
| --- | --- |
| Go | cloud.env、routes.json、events.json，单独控制库和观察缓存 |
| Redis | 只挂载 redis.acl |
| DocPilot 主机 | DP_DEPLOYMENT_TOKEN，按 DocPilot 的 deploy/cloud/OPSPILOT.md 配置独立发送、监控读取令牌和开关 |
| 工作台 | DP_BRIDGE_TOKEN、DP_ALERT_READ_TOKEN、DP_RETRY_TOKEN、DP_DEPLOYMENT_READ_TOKEN，按环境独立传递 |

DocPilot 仅允许四条规则，重写前保留 resource_service。先盘点已触发实例，再切换标签。确认 202 的 accepted、ignored、truncated 和控制库，分别核对恢复与工单。发布或回退只有已生效且健康才通知，超时后按原记录补交，409 人工复核。工作台只查已登记的运维指标及故障窗口内发布，监控实例须按环境隔离。抓取失败和发布的先后关系均不足以判定根因。登记为 boolean 的 *_up 指标在同一次范围查询中按 15 秒或长窗口的更粗间隔采样，最多检查 240 点。原证据预算优先保留告警附近的失败与后续状态。报告提示采样不完整时应缩小查询窗口并独立复核。

## SSH 与 Windows 工作台

先用 [sshd.conf](sshd.conf) 评审独立 tunnel 账号的 Match 配置。固定公钥，禁用交互与任意命令。宿主机防火墙须先限制 10.253.113.1:25175 只允许来自 10.253.113.2 的 TCP，实测其他成员拒绝。核查 sshd 有效配置与监听，禁止通配。Docker Desktop 演练以 .5 的专用 SSH 容器模拟宿主机网关。它不能验证真实 ECS 防火墙。

1. 新建 tmp/opspilot-docpilot/，放入仅本人可读的 tunnel_key 和经独立渠道核验的 known_hosts。用新身份和新工单库，保证每库一个调度器。将 [services.json](services.json)、两端共用的 routes.json 和身份文件放入此目录。身份的 principals 需列出 tenant_id、user_id、role 为 operator 和独立访问令牌的 token_sha256。按路由核对属主。
2. 在新终端设置 OPSPILOT_MODE=workbench、OPSPILOT_SSH_HOST 为获批 IPv4、POSTGRES_DSN 为独立工单库、INCIDENT_AUTH_FILE、INCIDENT_SERVICES_FILE、OPSPILOT_ROUTES_FILE 为绝对路径，并注入上表四个工作台令牌。SSH 端口可用 OPSPILOT_SSH_PORT 指定。不要继承原站点变量或加载云端环境文件。普通演练设置 OPSPILOT_DRILL=offline、MODEL_API_KEY=offline-only 和 MODEL_BASE_URL=http://127.0.0.1:9，演练 API 的 live 参数只在当前脚本适配器下使用。手工真实模型另行授权。
3. 从仓库根目录用虚拟环境 Python 运行 scripts/opspilot.py build、check、up。另一终端保持同一环境运行 status 或 down。回退先 down 再 rollback、check、up。此模式无需本机 Go。工作台监听 127.0.0.1:15175，正向 18092 和 19094 分别读取 Go 与 Prometheus。status 中 unavailable 列出断线组件，隧道进程退出后自动重连。本地历史仍可查，远端事件核查失败会阻止结案。
4. 检查告警中心、事件、队列和工单 ID。默认关闭自动诊断与修复。观察站点原目录、东京同步、端口和任务保持原样。

## 受限发布与回退

- 普通推送只跑 Checks。手工从受保护的 release/opspilot 分支运行 [发布工作流](../../.github/workflows/opspilot-release.yml)，仅接受已进入 main 的 SHA。设置仓库变量 OPSPILOT_CURRENT_DIGEST 和 OPSPILOT_CONFIG_SHA256（主机 --freeze 输出），环境 production-opspilot 仅允许该分支且要求有效审批人。配置环境秘密 OPSPILOT_HOST、OPSPILOT_DEPLOY_KEY、OPSPILOT_KNOWN_HOSTS。审批前核对摘要、平台、配置、迁移和回退目标。保留 Actions 审批人和运行记录。
- 主机使用独立 GHCR 只读登录。opspilot-deploy 不授予 Docker 组、终端或转发权限。用受限公钥强制执行 sudo -n /usr/bin/python3 -I /opt/opspilot/release.py，sudoers 只允许这一固定命令。部署文件、私有目录及上级目录归 root 且不得由部署账号写入。不解析 SSH_ORIGINAL_COMMAND。
- 获批后在主机写入一次性 /etc/opspilot/approved.json，五个字符串字段 revision、digest、current、compose、config 分别为 40 位提交、候选和上一健康镜像的 sha256: 摘要、Compose 文件和主机快照清单的 64 位 SHA256。主机清单绑定 Compose、路由与事件内容、挂载来源、目标和只读属性。私密文件只在主机逐字节比较，不在清单或流水线展示值或口令摘要。只支持两镜像均报告 --schema-version 为 3 的同配置原地升级。脚本取得 DocPilot 维护锁，复核维护门、运行镜像、环境、架构和数据库，再仅替换 control。检查 /healthz、/readyz、受保护的 /metrics、积压和回执，主机保留 release.jsonl。工作台离线时只记云端就绪，重连后补验端到端。
- frozen 目录由 root 在首次安装前生成，禁止原位修改或覆盖。预检、运行和回退均从该目录挂载。审批前核对当前健康摘要、运行环境与实际只读挂载，保留该配对。旧版直接挂载源文件的主机必须先另行安排配置迁移。需要换配置时先暂停发布、备份原材料和快照，在维护锁内停写并将旧快照整体归档，复核源文件后重新冻结、重新建容器并验收。恢复旧配置必须一起恢复原快照与匹配的源文件，重新核对两库和未决 ID。
- 候选失败时复查数据库兼容性，按旧摘要恢复 Go。兼容性未知、首次安装、配置变更或回退失败时停写核查。暂停上游新增转发，保留监控和待交，核对未决 ID，再撤销监控配置、隧道和新增网络。不要删除数据卷，不让 V1.1 接收器连接版本 3 的库。

## 备份与放行

统一停写，记录 UTC 时间、未决任务、未知回执和两个版本。控制库用 dc exec -T postgres pg_dump -U opspilot -Fc opspilot_control，工单库用对应 PostgreSQL 工具独立导出，备份加密存储。分别用 createdb 创建空目标，pg_restore --exit-on-error 到新库，校验 schema_versions、服务归属、事件和时间线。对比控制库 opspilot_control.incident_jobs 的 completed ID 与工单库 incidents 中 alert_delivery_digest 非空的 ID，核对租户、服务和环境，未决与切换后增量另列。Redis 重启后等待 12 个完整窗口。DocPilot 备份不覆盖上述数据。

正式容量验收需要 4 核 8 GB 同规格隔离环境。按空载、上传与 OCR、混合检索、告警突发和备份分冷暖缓存，各跑接入前后三轮，保留业务 P95、内存、CPU 限流、磁盘、热点、OOM 和重启。可用内存连续 3 分钟低于 512 MiB、可用磁盘低于 15%、OOM 或日常业务 P95 增幅超过 20% 即停止。缺同规格数据、生产审批验证或跨库差异未解释时暂缓上线。
