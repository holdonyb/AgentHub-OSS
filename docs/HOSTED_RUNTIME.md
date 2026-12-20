# 托管弹性云机运行时

本文说明按需云机的生命周期、后台协调方式、GCP 启动加固，以及与身份配额、模型网关、前端和运维之间的集成约定。验收条目见 [托管交付验收](HOSTED_ACCEPTANCE.md) 的 P4 与 P5。自托管模式不受影响：`AGENTHUB_CLOUD_RUNTIME_ENABLED` 默认关闭，关闭时不会创建租约，也不会调用云平台。

## 基本规则

一份租约对应一位成员在一个空间内的一个配置档（当前只有 `default`），最多拥有一台云机。

1. 注册、登录、浏览对话、查看状态都只读数据库，不调用云平台。
2. 只有一条已被接受且唯一的管家消息才构成用量需求。创建或启动云机之前，后台会重新确认这条需求仍然有效。
3. 处于 `stopped` 或 `deleted` 的租约保持原状，直到成员发出新的真实任务。巡检只负责回收，不负责恢复。
4. HTTP 请求只写数据库。所有云平台调用都在后台协调器中执行，请求不会因云平台变慢而阻塞。
5. 任何一步失败都会落到可回收的状态，不会留下无人管理的云机。

## 请求准入顺序

`POST /api/assistant/threads/{thread_id}/turns` 携带 `cloud_runtime` 时，服务端在同一个数据库事务内按以下顺序处理，任何一步拒绝都会整体回滚，不留下消息、租约变更或用量记录。

1. 校验对话属于当前成员和空间。
2. 校验消息内容、配置档与执行端。
3. 接受消息：幂等键、对话占用、引用来源的隐私授权、目标会话授权、工作范围。重复提交已完成或进行中的同一条消息直接返回原结果，不再进入后续步骤。
4. 锁定租约。执行端与现有云机不一致时拒绝。
5. 需要新增云机容量时调用 `check_cloud_capacity`。
6. 对这条已接受的消息调用 `reserve_cloud_turn`。
7. 记录需求：保存这一轮的执行记录，并把租约推进到对应的意图状态。
8. 提交事务，随后唤醒后台协调器。

云机已就绪时，第 7 步会直接排入推理任务。否则消息保持处理中，云机就绪后由服务端自动接续，客户端无需重发。

## 生命周期状态

| 状态 | 含义 | 离开方式 |
| --- | --- | --- |
| `requested` | 已记录需求，尚未创建云机 | 需求仍在则创建；需求已消失则转为 `deleted` |
| `provisioning` | 已发起创建，等待 Worker 首次上线 | Worker 心跳到达后转为 `ready`；超时或创建失败转为 `failed` |
| `starting` | 已请求唤醒已停止的云机 | 心跳到达后转为 `ready`；云平台迟迟无法启动则回到 `stopped`；云机已启动但 Worker 无响应则转为 `failed` |
| `ready` | 云机运行中，可接收任务 | 空闲到期且无进行中的工作时转为 `stopping` |
| `stopping` | 已决定停机，等待云平台确认 | 确认停止后转为 `stopped` |
| `stopped` | 已停机，磁盘保留 | 新任务到来转为 `starting`；保留期满转为 `deleting` |
| `deleting` | 已发起删除，等待云平台确认 | 确认资源不存在后转为 `deleted` |
| `deleted` | 云平台已确认无资源 | 新任务到来时以全新的 Worker 身份转为 `requested` |
| `failed` | 上一次启动失败，资源待清理 | 清理并确认后转为 `deleted`；新任务到来时先清理旧资源再重建 |

旧数据中的 `idle` 与 `ready` 等价。

补充规则：

- 进行中的云端消息、排队或执行中的任务都算作占用，占用期间不会因空闲而停机。
- 成员主动停止时，会取消这台云机上进行中的云端消息，再进入 `stopping`；尚未完成首次启动的云机直接删除。
- 云机在运行期间被外部删除时，受影响的消息以明确的错误结束，租约转为 `deleted`，成员重发后才重建。已停止的云机被外部删除时，下一条真实任务会触发重建。
- 每次重建都会更换 Worker 身份。旧身份的凭据立即作废，遗留任务被取消，并且不能再被选作执行端，因此旧云机无法继续领取任务。成员对旧身份的授权保留，在那台云机上产生的会话记录仍可查看。
- 同名云资源若不带有本租约的标签，系统不会接管、启动、停止或删除它，租约停在 `failed` 并等待管理员处理。

## 后台协调

协调器对每份租约执行同一套步骤，多个 API 进程可以同时运行。

1. 领取：用带过期时间的单次占用标记写入租约，写入成功的进程才能继续。进程崩溃后占用自动过期。
2. 观察：读取云平台上这台云机的实际状态与标签。
3. 决策：在持有行锁的短事务里，结合最新的租约状态、需求与截止时间得出下一步，并先把意图写入数据库。
4. 执行：每轮最多发出一次会改变云资源的调用。
5. 记录：写入结果并释放占用。

意图先于调用落库，所以进程在任意位置中断后，下一轮都能通过观察继续推进：创建中断后按标签接管同一台云机，停机与删除中断后继续等待确认。创建请求按实例名幂等，不会出现重复云机。

## 时限

| 时限 | 配置项 | 起算点 |
| --- | --- | --- |
| 冷启动 | `AGENTHUB_CLOUD_RUNTIME_PROVISION_TIMEOUT_SECONDS` | 发起创建或唤醒的时刻，与历史活跃时间无关 |
| 单轮推理 | 固定 15 分钟 | 推理任务真正排入云机的时刻，不含冷启动 |
| 空闲停机 | `AGENTHUB_CLOUD_RUNTIME_IDLE_SECONDS` | 最近一次任务活动 |
| 保留删除 | `AGENTHUB_CLOUD_RUNTIME_RETENTION_SECONDS` | 最近一次任务活动 |

等待云机期间，消息保持处理中并持续续期；冷启动超时后消息以超时错误结束，租约随之回收。

## GCP 启动加固

控制面按空闲时间停机，按最近一次实际活动的保留期限删除。GCP 另设连续运行上限 `AGENTHUB_CLOUD_RUNTIME_MAX_RUN_SECONDS`，默认 86400 秒，达到上限时由云平台直接删除虚拟机，启动盘也设置自动删除。它只保护持续运行的实例。已停止的实例仍需控制服务正常回收磁盘，退出前必须清空租约并核对平台账单资源。超过上限的长任务可能中断，应在任务前将重要结果保存到持久空间。

- **仅 HTTPS**：`AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL` 必须是 `https://` 地址，否则拒绝创建云机。启动脚本的所有下载都限制为 TLS 1.2 以上，并禁止跳转到非 HTTPS 地址。
- **安装包校验**：Worker 安装包在解压前校验 SHA-256。配置了 `cloud_runtime_worker_package_sha256` 时以它为准，并关闭 Worker 自动更新；未配置时取同源 `worker-bundles-manifest.json` 中的摘要。摘要缺失或不匹配时启动终止。Node.js 通过带签名的软件源安装，执行端 CLI 固定版本。
- **元数据不含凭据**：启动脚本只包含服务地址、Worker 编号和软件版本。云机启动后在本机生成随机密钥，把密钥的摘要写入自己的来宾属性，再通过 HTTPS 用密钥本身换取一次性注册令牌。控制面通过云平台 API 读取来宾属性并核对实例标签与实例编号，确认请求确实来自这台云机。注册令牌 15 分钟内有效、只能使用一次，Worker 完成注册后不再签发。
- **最小权限**：云机不挂载服务账号，无法访问任何云平台 API；启用安全启动、vTPM 与完整性监控；禁用项目级 SSH 密钥和串口；带有 `agenthub-runtime` 网络标签，便于防火墙拒绝入站。Worker 令牌只对应这一台云机，授权只授予租约所属成员。
- **重启恢复**：启动脚本在每次开机时运行，各步骤幂等。已完成注册的云机只恢复 Worker 服务；首次启动中途重启的云机从未完成的步骤继续。

控制面所用服务账号建议只授予以下权限，并限定在云机所在项目：`compute.instances.create`、`get`、`start`、`stop`、`delete`、`setMetadata`、`setLabels`、`setTags`、`getGuestAttributes`，`compute.disks.create`，`compute.subnetworks.use`、`useExternalIp`，`compute.zoneOperations.get`。云机不挂载服务账号，因此不需要 `iam.serviceAccounts.actAs`。组织策略若禁用了来宾属性，需要为该项目放开。

## 集成约定

### 配置（由身份与配置负责方提供）

运行时通过 `getattr` 读取以下可选配置，缺省时使用括号内的值。

| 配置 | 默认 | 用途 |
| --- | --- | --- |
| `hosted_enabled` | `False` | 为真时启用配额准入 |
| `cloud_runtime_worker_package_sha256` | 空 | 固定 Linux Worker 安装包摘要，64 位十六进制 |
| `cloud_runtime_profiles` | `["default"]` | 允许的配置档 |
| `cloud_runtime_subnetwork` | 空 | 云机所在子网 |
| `cloud_runtime_boot_disk_gb` | `30` | 启动盘大小 |

### 配额（`app/hosted_quota.py`）

仅在 `hosted_enabled` 为真时调用。两个函数都是同步函数，在请求事务内执行，不提交，以 `HTTPException` 表示拒绝。

```python
check_cloud_capacity(db, actor, settings, *, profile: str, backend: str) -> None
reserve_cloud_turn(db, actor, settings, *, turn_id: str, profile: str, backend: str) -> None
```

- `check_cloud_capacity` 只在需要新增容量时调用：成员在该配置档下没有租约，或租约处于 `deleted`、`failed`。调用发生在写入租约之前。占用容量的状态为 `requested`、`provisioning`、`starting`、`ready`、`idle`、`stopping`、`stopped`、`deleting`；调用方自己处于 `deleted` 或 `failed` 的租约不应计入。唤醒已停止的云机不调用此函数。
- `reserve_cloud_turn` 对每一次被接受的消息调用一次，包括同一条消息的显式重试，因此需要按 `turn_id` 幂等。重复提交直接返回原结果时不会调用。
- `hosted_enabled` 为真而模块无法导入时，请求以 `503 CLOUD_RUNTIME_QUOTA_UNAVAILABLE` 拒绝。
- 云机启动失败的消息状态为 `failed` 且没有推理任务，记账方可据此释放预留。

### 模型凭据（`app/hosted_gateway.py`，可选）

云机上的执行端需要可用的模型凭据才能完成真实任务。凭据不进入元数据，只在启动证明通过后随注册响应经 HTTPS 下发，写入云机上仅 root 可读的环境文件。

```python
issue_runtime_environment(db, lease, settings) -> dict[str, str]
revoke_runtime_environment(db, lease, settings) -> None
```

- `issue_runtime_environment` 返回 Worker 进程的环境变量，例如 `CLAUDE_CODE_OAUTH_TOKEN`。变量名需匹配 `[A-Z][A-Z0-9_]{1,63}`，最多 16 项；值为不含空白与引号的单行文本，最长 4096 个字符。建议按租约签发、可单独撤销。抛出异常时注册响应返回 503，云机会重试。
- `revoke_runtime_environment` 在这一代云机作废时调用，此时 `lease.worker_id` 仍是被作废的身份。它只应写数据库，异常会被记录但不阻塞回收。
- 模块不存在时不下发任何环境变量，云机需要由其他方式完成执行端登录。

### 前端

接口路径与返回结构保持不变。

- `GET /api/assistant/runtimes` 的云机项：`status` 为 `available`（尚无租约）、`online`（`ready`）或生命周期状态；`cloud_runtime` 为租约摘要。云机对应的 Worker 不再作为普通执行端重复列出。
- `GET /api/assistant/cloud-runtime` 返回 `{enabled, lease}`。
- `POST /api/assistant/cloud-runtime/stop` 记录停机意图后立即返回，停机在后台完成。
- 发送消息后返回 200，消息 `status` 为 `processing`。启动失败、超时、被回收和主动停止都体现在该消息的 `status` 与 `error` 上，可直接用同一个 `request_key` 重试。

发送消息时可能返回的云机相关错误码：

| 错误码 | 状态码 | 含义 |
| --- | --- | --- |
| `CLOUD_RUNTIME_DISABLED` | 503 | 未启用云端执行环境 |
| `CLOUD_RUNTIME_ROUTE_CONFLICT` | 422 | 同时指定了云机与现有 Worker |
| `CLOUD_RUNTIME_PROFILE_UNSUPPORTED` | 422 | 配置档不在允许范围内 |
| `CLOUD_RUNTIME_BACKEND_UNSUPPORTED` | 422 | 执行端不受支持 |
| `CLOUD_RUNTIME_BACKEND_MISMATCH` | 409 | 与现有云机的执行端不一致 |
| `CLOUD_RUNTIME_QUOTA_UNAVAILABLE` | 503 | 托管模式下额度服务不可用 |
| `ASSISTANT_RUNTIME_UNAVAILABLE` | 409 | 以普通 Worker 方式指定了托管云机 |

配额拒绝使用 `hosted_quota` 自己的错误码。

### 应用装配与运维

- 不需要修改应用装配。云机路由随管家路由一并挂载，请勿重复注册。
- 本地开发或联调可在应用启动前设置 `app.state.cloud_runtime_provider`，使用 `app.cloud_runtime_local.LocalCloudProvider` 代替真实云平台。
- 后台协调只在 `AGENTHUB_CLOUD_RUNTIME_ENABLED` 为真时运行。关闭该开关之前先回收全部云机：

  ```sh
  python -m app.cloud_runtime_reaper drain
  ```

  该命令取消进行中的云端消息，删除所有租约名下的云机并等待云平台确认，仍未回收的租约会列出并以非零状态退出。
- 回滚顺序：先停止新的云端消息入口，执行上述回收命令并确认输出为空，再关闭开关。租约记录保留，可用于核对云平台上按 `managed-by=agenthub` 标签筛选的资源是否为零。

## 本地验证

以下检查只使用本地 SQLite、合成账号和本地云平台替身，不访问真实云平台。

```powershell
.\.venv\Scripts\python.exe -m pytest apps/api/tests/test_cloud_runtime.py apps/api/tests/test_elastic_lifecycle.py apps/api/tests/test_elastic_turns.py apps/api/tests/test_elastic_boot.py -q
.\.venv\Scripts\python.exe -m pytest apps/api/tests/test_assistant.py apps/api/tests/test_assistant_execution.py apps/api/tests/test_assistant_api_execution.py -q
```

## 已知限制

- 真实云平台上的首次启动、停机唤醒与无残留回收需要在正式域名下单独验证，不在本地检查范围内。
- 云机内的 Worker 以 root 运行。Ubuntu 24.04 默认限制非特权用户命名空间，执行端的只读沙箱在非 root 身份下尚未验证；隔离边界是单租户云机本身，云机没有云平台身份。
- 一份租约只安装一种执行端。更换执行端需要等这台云机被删除后重建。
- 后台协调只在开关开启时运行，关闭开关前必须先执行回收命令。
- 升级前创建、仍在处理中的云端消息使用旧的幂等摘要，升级后用同一个 `request_key` 重试会被判为内容不一致，需要新建一条消息。
