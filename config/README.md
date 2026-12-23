# 本机部署配置

在项目根目录运行 `.\ops.ps1` 查看状态，`.\ops.ps1 check` 校验下次启动要用的配置。启停命令见[本机运行说明](../README_LOCAL.md#常驻实例)。

**新增业务服务**请看[多服务接入示例](../deploy/profiles/README.md)。在站点下新增 `platform.json`，按清单加载 `services/<名称>.json` 和 `secrets/<名称>.json`。现有站点使用 `include_existing: true` 追加路由。没有 `platform.json` 时沿用下表中的原配置。

| 想查看什么 | `sopilot/` 常驻站点 | `docpilot/` 独立工作台 |
| --- | --- | --- |
| 告警来源、标签和规则 | `routes.json` | `routes.json` |
| 服务登记和取证入口 | `services.json` | `services.json` |
| 诊断模型默认值 | `config.json` | `config.json` |
| 批写、派发并发和 Redis 观察 | `v11.local.json`，按制品启用 | 云端 Go 管理 |
| 身份与连接凭据 | `auth.json`、`site.json` | `auth.json`、`bridge.local.json` |

本机站点目录受权限保护，Git 只跟踪本说明。修改前先确认站点，修改后运行 `.\ops.ps1 check`。已运行的进程不会自动切换目录，DocPilot 的本机配置也不会修改云端接收器。

运行状态、日志、制品、备份和 SSH、Redis 等专用凭据仍留在各自的 `tmp/opspilot-*/`。旧安装缺少对应站点目录时沿用原路径。根目录的 `config.json` 和 `services.local.json` 供本地开发使用。
