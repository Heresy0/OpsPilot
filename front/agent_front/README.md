# OpsPilot 故障工作台

工作台使用 Vue 3、TypeScript 和 Vite。[App.vue](src/App.vue) 负责身份、导航和跨页面打开工单。连接真实后端并使用 operator 身份后，可进入告警中心、故障事件和服务与诊断队列。

## 按页面查代码

| 页面或功能 | 前端入口 | 后端接口 |
| --- | --- | --- |
| 告警中心、热点与规则筛选 | [AlertPanel](src/AlertPanel.vue) · [AlertHeat](src/AlertHeat.vue) | [alerts.py](../../app/api/alerts.py) |
| 故障事件、成员与时间线 | [EventPanel](src/EventPanel.vue) · [EventView](src/EventView.vue) · [EventHistory](src/EventHistory.vue) | [events.py](../../app/api/events.py) |
| 工单与诊断历史 | [IncidentPanel](src/IncidentPanel.vue) · [FollowupPanel](src/FollowupPanel.vue) | [incidents.py](../../app/api/incidents.py) |
| 服务与诊断队列 | [OperationsPanel](src/OperationsPanel.vue) | [operations.py](../../app/api/operations.py) |
| 实时进度与报告 | [sse.ts](src/sse.ts) · [ReportView](src/ReportView.vue) | [runs.py](../../app/api/runs.py) |
| 审批与恢复验证 | [RepairPanel](src/RepairPanel.vue) | [repairs.py](../../app/api/repairs.py) |
| 排障手册 | [RunbookPanel](src/RunbookPanel.vue) | [runbooks.py](../../app/api/runbooks.py) |

## 离线演示

在仓库根目录执行 `npm.cmd --prefix front/agent_front run build:demo`，用浏览器打开 `output/incident-demo.html`。桌面默认展示示例报告，手机从工单列表进入详情。演示可创建和编辑工单、运行免费诊断、查看诊断历史和排障手册。示例数据保存在当前页面内存，重新加载即恢复初始数据。

## 启动

先检查[常驻实例](../../README_LOCAL.md#常驻实例)。常驻站点和开发服务器都使用 `5174`。已有站点时直接访问[工作台](http://127.0.0.1:5174/)，不要再启动开发服务。

在独立开发环境首次安装依赖时，在仓库根目录执行 `npm.cmd --prefix front/agent_front ci`。随后用两个终端分别启动后端和前端。

```powershell
.\.venv\Scripts\python.exe local_run.py backend
# 另一个终端
.\.venv\Scripts\python.exe local_run.py frontend
```

[开发服务器配置](vite.config.ts)仅监听 `127.0.0.1:5174`，端口被占用时退出。代理按 `INCIDENT_API_TARGET` 或 `PORT` 连接后端，默认端口为 `8003`。修改配置后重启前端。模型密钥保留在服务端。

## 使用

1. 在“连接工作台”输入本项目访问令牌，点击“验证身份并连接”。可直接粘贴 token 或带 Bearer 前缀的内容。认证通过后，侧栏显示租户、用户和权限。
2. 在“工单工作台”点击列表上的加号创建工单，或选中已有工单并打开“工单信息”。选择“已登记服务”或“开发案例”。只有一个真实服务时自动填充；可以修改标题和症状。真实服务初始内容是状态核查，不预设故障。
3. 通过本地时间选择器和15分钟/1小时/24小时按钮设置窗口，发生时间须在窗口内。创建或保存工单不调用模型。
4. 保存后打开“诊断”，设置模型与工具预算。真实服务必须使用 live；免费脚本模式只用于开发案例。勾选本次付费授权，再点击“启动付费诊断”。修改预算会清除授权。
5. 在“诊断”查看进度、当前报告与证据，也可从最新报告补充信息并发起关联诊断。在“历史”只读查看历次报告。事件回放、断线重连、刷新后重新认证只读取已有运行，不重新发起诊断。
6. 后端准入的故障报告可在“修复方案与执行”创建提案。选择已登记目标，填写处理依据并勾选当前观测；也可采用诊断中的结构化修复建议。默认 `autonomous_v2` 报告支持人工核查。
7. operator 核对影响、失败处理和恢复条件，勾选审批确认并批准。审批不会执行；随后需要再次勾选执行确认并点击执行。页面显示阶段记录与恢复观测。
8. operator 使用人工确认功能记录实际原因和解决结果；这是关闭工单与保存经验，修复验证通过不会自动关闭工单。

运维身份也可以从侧栏打开独立的 Runbooks 页面。选定服务、环境和版本后可查看已有手册，上传时先预览切分，再确认导入。

令牌仅保存在当前页面内存，刷新后须重新输入。sessionStorage 保存当前身份下的工单ID、运行ID、事件序号、尚未确认的诊断请求参数，以及修复创建请求和按方案绑定的执行请求编号；修复创建请求可能包含人工处理依据、适用条件、风险、预期验证与证据编号，不保存令牌或完整日志。启动或执行响应丢失时，显式重试沿用原幂等请求编号；页面不会自动重发写请求。

修复目标通过新增只读接口 `GET /api/v1/incidents/{incident_id}/repair-capabilities` 获取，按工单归属与服务登记过滤，不返回 Docker 地址、容器 ID、context 或凭据。当前页面只提供已登记的重启动作；合成案例、状态核查、未通过复核或旧工单版本不能创建真实修复方案。普通用户可查看和提案，审批与执行由后端再次检查 operator 权限。

执行期间每2秒只读查询阶段状态；页面刷新、重新认证和手动刷新不会启动修复。过期、工单变更或配置变更后的方案需要重新创建和审批。执行异常或中断需要人工处理，不能通过新请求编号重复执行同一方案。

## Grafana 监控与工单观测图表

在 Grafana 的知识库看板 `enterprise-knowledge-rag` 中，打开任一目标面板的「分享 → 嵌入」，复制 iframe 的 `src`。将各环境的链接放在前端目录 `front/agent_front/.env.local`，或在构建时提供同名环境变量。下面的地址是配置示例。

```dotenv
VITE_GRAFANA_STAGING_EMBED_URL="https://grafana-staging.example.com/d-solo/enterprise-knowledge-rag/enterprise-knowledge-rag?orgId=1&panelId=panel-1&__feature.dashboardSceneSolo=true"
# VITE_GRAFANA_PRODUCTION_EMBED_URL="https://grafana.example.com/d-solo/enterprise-knowledge-rag/enterprise-knowledge-rag?orgId=1&panelId=panel-1&__feature.dashboardSceneSolo=true"
# VITE_GRAFANA_WORKER_SERVICE=enterprise-indexing
```

同域网关已经代理 Grafana 时，也可以配置 `/grafana/d-solo/…` 形式的路径。每个环境填写对应部署的看板，使用该环境独立的数据源，或使用已经按环境过滤的看板链接。现有知识库看板的查询按 Prometheus job 筛选，两个环境共用数据源时需要先补齐环境过滤。`VITE_GRAFANA_WORKER_SERVICE` 默认为 `enterprise-indexing`，填写工单中登记的服务标识即可覆盖。修改变量后重启开发服务器或重新构建前端。

打开工单详情的「观测图表」后，会加载面板 1「活跃索引 Worker」和面板 3「索引任务状态」，时间范围取工单已保存的起止时间。缺少对应环境配置时，页面会显示提示。开发案例和离线演示会显示说明。Grafana 需要允许嵌入，并使用自己的登录会话验证查看权限。`VITE_` 变量会进入浏览器构建产物，请在这些地址中仅填写公开配置，例如路径、组织 ID 和看板变量。

登录工作台后，可以从左侧「Grafana 监控」打开同一个完整看板。页面复用对应环境的嵌入地址，使用 Grafana 看板默认时间范围。配置多个环境时，只展示当前身份登记可访问的环境。可以用「在 Grafana 中打开」单独登录并查看。

## 验证

工单表单增加“核查目的”：状态核查只复核观测和覆盖限制，故障诊断分析原因与建议。登记服务新工单默认状态核查，旧工单按故障诊断兼容；可以手动修改并保存修订。目的未保存时无法启动。状态核查结果不会出现人工确认解决表单。后端代码更新后必须重启再使用新增字段。

```powershell
# 本目录
npm run build
```

本轮类型检查和生产构建通过。临时浏览器检查覆盖创建、预算授权、报告HTML转义、刷新/回放不重复启动、令牌不持久化及移动端布局；真实后端只执行GET核对健康、身份、服务和工单列表。模拟的live响应不代表真实模型诊断质量，未执行真实付费调用或数据库写入。

修复页面的免费检查使用隔离浏览器和模拟接口，验证提案、独立审批、显式执行、断线刷新后的请求编号复用、过期/归属/状态门禁与移动端布局。它不代表知识库真实修复已执行；本轮没有调用付费模型或重启业务容器。

2026-10-10后续试点：用户确认修复成功、知识库文档成功入库。此项为用户反馈的实际业务结果，与上述模拟检查分开记录；未另行核验正式工单闭单或检索结果。后端对应修复与诊断/复核定向免费回归71项通过，诊断者及复核者收到相同登记能力和恢复规则。

审批依据完善：新提案填写适用条件、风险和预期验证；选择诊断建议自动填入，编辑后作为人工提案保存。已有方案显示数据库保存的三项依据，并区分已复核建议来源和人工提案；审批确认包括人工核实执行前条件。旧方案不自动补写，缺失内容明确提示。相应后端回归37项、隔离数据库7项及模拟浏览器11个场景通过，前端类型和构建检查通过。浏览器覆盖建议自动填入、刷新保留快照、人工编辑来源、旧方案提示及原有审批/执行门禁。

这是开发调试页面，已提供修复方案、审批、执行及进度。没有服务管理页面、任务查询或扩缩容/回滚操作页面。Vite代理仅用于开发；生产部署需要单独配置静态资源与API代理。新增能力接口需要重新加载后端代码。
