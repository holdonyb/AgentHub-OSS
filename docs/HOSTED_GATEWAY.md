# 托管模型网关

本文说明弹性云机如何在不持有任何模型凭据的前提下完成管家推理，以及与云机运行时、Worker、应用装配之间的集成约定。验收条目见 [托管交付验收](HOSTED_ACCEPTANCE.md) 的 P5（模型凭据隔离、可执行真实任务）与 P3（用量可查可审计）。云机生命周期见 [托管弹性云机运行时](HOSTED_RUNTIME.md)。

自托管不受影响：成员自己电脑上的 Worker 仍然使用本机已登录的订阅，不会访问网关，网关也不接受它们的请求。

## 工作方式

1. 成员发出第一条云端消息，运行时创建云机。云机完成启动证明后，注册响应里只多出一个不含机密的标志 `AGENTHUB_ASSISTANT_GATEWAY=hosted-v1`。
2. 云机上的 Worker 领取 `assistant_inference` 任务后不启动本机 CLI，而是用自己的 Worker 令牌请求网关。请求体只有 `worker_id` 和本次领取的 `attempt`。
3. 控制面核对身份和归属，取出自己排入这个任务的上下文与工具列表，调用运营方配置的模型服务，校验回复后返回给 Worker。
4. Worker 把回复作为任务结果提交。工具调用、多轮推进、取消和结果展示沿用现有流程。

整个过程中，模型密钥只存在于控制面进程内。云机拿不到密钥，也无法决定发给模型的内容、模型名称或服务地址。

## 启用条件

在托管模式中，云机必须通过模型网关。没有可用模型配置会在分配机器前拒绝任务。控制面逐轮检查原任务、权限、领取次数和额度记录。

`AGENTHUB_HOSTED_GATEWAY_PROVIDER=vertex` 使用控制服务附加身份的短期令牌，仅向固定的 Google 全球兼容接口发送请求。模型由 `AGENTHUB_HOSTED_VERTEX_MODEL` 指定。令牌不发送到执行机。工具调用续接所需的不透明签名只保存在该轮所属的加密记录，下一轮由网关补回，在最终回答或调用失败时清空。客户端和 Worker 均无法指定目标模型或请求地址。

`AGENTHUB_HOSTED_GATEWAY_PROVIDER=configured` 使用下表中的 OpenAI 兼容服务配置。

| 配置 | 要求 |
| --- | --- |
| `AGENTHUB_CLOUD_RUNTIME_ENABLED` | 为真 |
| `AGENTHUB_VOICE_AGENT_PROVIDER` | 不是 `disabled` |
| `AGENTHUB_VOICE_AGENT_MODEL` | 非空，网关只使用这一个模型 |
| `AGENTHUB_VOICE_AGENT_API_KEY` 或 `AGENTHUB_OPENAI_API_KEY` | 非空 |
| `AGENTHUB_VOICE_AGENT_BASE_URL` | OpenAI 兼容服务的地址，默认 `https://api.openai.com/v1` |
| `AGENTHUB_VOICE_AGENT_TIMEOUT_SECONDS` | 单次调用的时限，网关最多取 90 秒 |

任何一项不满足时：新注册的云机不会收到标志，Worker 保持原有行为；网关接口返回 `503 HOSTED_GATEWAY_UNAVAILABLE`，不会调用模型，也不会消耗这一轮的调用机会。

## 按需推理

本地模式面向已有 GPU 的小规模团队。控制服务需配置 `AGENTHUB_HOSTED_GATEWAY_PROVIDER=local`、`AGENTHUB_HOSTED_LOCAL_MODEL=Qwen3-8B` 和独立的 `AGENTHUB_HOSTED_LOCAL_KEY`。密钥为随机生成的 32 字节小写十六进制值，只保存在控制服务的受限环境文件和模型主机的 `/etc/agenthub-hosted-llm/api-key`。两处文件由 root 持有，权限 0600。模型请求仅发送到应用公开 HTTPS 源下的固定路径，客户端、任务和 Worker 不能改变目标。

1. 先准备独立的模型文件与 [llama.cpp 服务](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)。验证过的组合为构建 `3f545be` 和 [Qwen3-8B-Q4_K_M.gguf](https://huggingface.co/Qwen/Qwen3-8B-GGUF/tree/7c41481f57cb95916b40956ab2f0b139b296d974)（Apache-2.0），SHA-256 为 `d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785`。模型和推理程序单独安装，客户端包中不包含权重。
2. 检查 `deploy/systemd/agenthub-hosted-*` 中的二进制、模型路径和设备。模型只在 GPU 0 空闲显存至少 16 GiB 时尝试启动，并发槽位为 1，采用独立动态用户和回环监听。将三个单元安装到 `/etc/systemd/system`，执行 `systemctl daemon-reload` 与 `systemctl enable --now agenthub-hosted-proxy.socket`。只启用套接字。代理最后一个连接关闭后 90 秒退出，模型服务随之退出。这里只回收推理进程，成员云机有独立的停机和删除期限。
3. 仅在应用的 HTTPS 虚拟主机引入 `deploy/nginx/agenthub-hosted-local-inference.conf.template`。将占位符换成控制服务的固定出口地址，直接检查连接来源，确保套接字属主与反向代理用户相同。禁止通配来源和来自浏览器的模型访问。先运行 `nginx -t`，再重载。外网请求应被拒绝，受信来源无密钥请求也应被拒绝。
4. 在控制机上用发布镜像运行下方验证。脚本从标准输入读取模型密钥，使用临时数据库、合成账号和内存云机，通过真实网关完成两轮工具调用、幂等重放与超额拒绝。它不会创建 GCP 资源。镜像不要挂载生产数据库或应用环境文件。

```bash
sudo cat /run/agenthub-hosted-local/api-key | sudo docker run --rm -i \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --memory=768m --pids-limit=128 --cpus=1 --tmpfs /tmp:rw,nosuid,nodev,noexec,size=96m \
  agenthub-hosted-api:latest python scripts/smoke-hosted-local.py --origin https://app.myagenthub.dev
```

上例使用发布时临时传入的根用户密钥文件，校验后移除临时副本。轮换时同步更新两端密钥，在无进行中任务时重启套接字和模型服务，并重新验证冷启动和空闲退出。网关不可用时保留错误和重试入口，禁止回退到成员订阅或未获授权的云端模型。

## 安全边界

- **凭据隔离**：密钥不进入云机元数据、注册响应、任务内容、任务结果和审计记录。下发给云机的只有上述标志。
- **不是通用转发**：接口不接受提示词、模型、地址或任何额外字段，多余字段直接返回 422。发给模型的内容只来自控制面自己为这一轮排入的任务。
- **身份与归属**：调用方必须持有有效的 Worker 令牌；任务必须是这台 Worker 领取并仍在执行的 `assistant_inference` 任务，`attempt` 与本次领取一致；发起消息的成员当前仍有权限；任务所属的消息走的是云端执行环境，并且这台 Worker 正是该成员在该空间的云机。成员自己电脑上的 Worker 一律拒绝。
- **模型范围**：只调用管理员配置的模型。任务里若指定了其他模型，返回 `403 HOSTED_GATEWAY_MODEL_NOT_ALLOWED`。
- **工具范围**：只向模型提供服务端定义、且本轮允许的工具。模型返回了范围之外的工具调用时，这一轮按失败处理。
- **重放与开销**：每个任务只能换取一次模型调用，由数据库唯一约束保证，并发重复请求只有一个成功。每条消息最多 10 次调用。单次输出上限 1800 个 token，上下文上限 256 KB。托管模式下每条消息另受 [云端配额](HOSTED_IDENTITY.md#云端配额) 约束。
- **失败不自动重买**：模型服务出错、超时或回复无效时，这一轮的调用机会已经用掉，任务以失败结束，成员重试后才会产生新的调用。
- **中途停止**：调用进行期间每 2 秒复核一次，返回前再复核一次。消息被取消、云机被停止或回收、成员权限变化时，立即中断对模型服务的请求，回复不会交给云机。
- **按代撤销**：云机这一代作废时，运行时调用 `revoke_runtime_environment` 写入撤销标记，网关此后拒绝这个 Worker 身份。标记每代只写一次。
- **对外请求**：只访问管理员配置的地址，不跟随跳转。模型服务返回的错误内容不会写入响应、日志或审计记录。

## 接口

```
POST /api/worker/jobs/{job_id}/assistant-gateway
POST /api/internal/jobs/{job_id}/assistant-gateway
Authorization: Bearer <Worker 令牌>

{"worker_id": "cloud-…", "attempt": "2026-12-20T08:00:00.250000Z"}
```

两个路径行为相同，分别对应公网中继和内网直连。托管入口只开放 `/api/worker/`。成功时返回：

```json
{
  "message": {"role": "assistant", "content": "…", "tool_calls": []},
  "model": "<配置的模型>",
  "usage": {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144}
}
```

响应带有 `Cache-Control: no-store`。`tool_calls` 仅在模型请求工具时出现。

| 状态码 | `code` | 含义 |
| --- | --- | --- |
| 403 | `WORKER_TOKEN_INVALID` / `WORKER_ID_MISMATCH` | 令牌无效，或令牌与 `worker_id` 不一致 |
| 404 | `JOB_NOT_FOUND` | 任务不存在、不属于这台 Worker，或已经结束 |
| 409 | `JOB_ATTEMPT_STALE` | `attempt` 不是当前这次领取 |
| 403 | `HOSTED_GATEWAY_FORBIDDEN` | 不是该成员的云机，或这一代云机已被撤销 |
| 403 | `HOSTED_GATEWAY_MODEL_NOT_ALLOWED` | 任务指定了未开放的模型 |
| 409 | `HOSTED_GATEWAY_REQUEST_INVALID` | 任务内容缺失或超出上限 |
| 409 | `HOSTED_GATEWAY_REPLAYED` | 这个任务已经调用过模型 |
| 409 | `HOSTED_GATEWAY_WITHDRAWN` | 调用期间消息被停止或权限变化，回复不予返回 |
| 429 | `HOSTED_GATEWAY_BUDGET_EXHAUSTED` | 这条消息的调用次数已达上限 |
| 429 | `HOSTED_GATEWAY_PROVIDER_LIMITED` | 模型服务限流 |
| 502 | `HOSTED_GATEWAY_PROVIDER_FAILED` | 模型服务出错、超时或回复无效 |
| 503 | `HOSTED_GATEWAY_UNAVAILABLE` | 未配置服务端模型，或云端执行环境未启用 |

成员权限或来源发生变化时，接口沿用现有的 `RESOURCE_ACCESS_DENIED`、`ASSISTANT_INFERENCE_STALE` 等错误码。

## Worker 侧行为

标志存在时，`agenthub_worker.assistant_inference.execute` 只走网关，不检查本机订阅，不启动 CLI，网关失败时也不会退回本机 CLI。标志不存在时行为与之前完全一致。

标志的读取顺序：

1. Worker 进程的环境变量。云机上由 systemd 从 `/etc/agenthub-cloud/runtime.env` 注入。
2. 环境变量不存在时，在 Linux 上直接读取同一个文件。新云机的第一个 Worker 进程由安装脚本在 systemd 服务建立之前启动，第一轮任务通常就由它领取，此时只有文件可读。

显式设置的环境变量优先，设为空值即可在单台机器上关闭。

Worker 只在控制面地址为 HTTPS（或本机回环地址）且持有 Worker 令牌时发起请求，单次等待最多 110 秒。失败时任务以下列前缀结束，沿用现有的错误分类：

| 情况 | 任务错误前缀 |
| --- | --- |
| 限流或调用次数用完（429） | `ASSISTANT_QUOTA_EXHAUSTED` |
| 控制面明确拒绝（403、404、409，带错误码） | `ASSISTANT_CANCELLED` |
| 其他情况：网关未配置、模型服务失败、网络不通、回复无效 | `ASSISTANT_GATEWAY_UNAVAILABLE` |

任务结果的 `source.kind` 为 `hosted_gateway`，`usage` 为模型服务返回的用量。

## 审计

每次调用都写入现有的事件记录，可通过事件接口查询。记录中不含提示词、回复和密钥。

| 事件 | 来源 | 内容 |
| --- | --- | --- |
| `assistant.gateway.call` | 任务 | 消息编号、轮次、模型。写入即代表这个任务的调用机会已用掉 |
| `assistant.gateway.completed` | 任务 | 消息编号、轮次、模型，以及输入、输出、合计用量 |
| `assistant.gateway.failed` | 任务 | 失败原因的错误码 |
| `assistant.gateway.revoked` | 云机的 Worker 身份 | 对应的租约编号 |

前三类事件挂在推理任务上，可见范围与任务相同，即发起消息的成员本人。

## 与云机运行时的约定

`app/hosted_gateway.py` 实现运行时约定的两个函数，签名与 [运行时文档](HOSTED_RUNTIME.md#模型凭据apphosted_gatewaypy可选) 一致。

```python
issue_runtime_environment(db, lease, settings) -> dict[str, str]
revoke_runtime_environment(db, lease, settings) -> None
```

- `issue_runtime_environment` 不读写数据库。满足启用条件时返回 `{"AGENTHUB_ASSISTANT_GATEWAY": "hosted-v1"}`，否则返回空字典。它不抛出异常，重复调用结果相同。
- `revoke_runtime_environment` 只写数据库，在调用方的事务内写入一条撤销标记，随事务提交或回滚。同一代重复调用不会重复写入，也不会影响调用方的事务。
- 网关在每次调用时依据实时状态授权，不依赖注册时的记录。因此没有下发标志的云机即使自行设置环境变量，也只能在满足启用条件时得到与正常云机相同的服务。

## 应用集成

FastAPI 在应用工厂中注册了中继和内网两条网关路由，托管代理屏蔽内网入口。Worker 的登录配置不参与托管网关推理。托管部署关闭未计入配额的管家直连调用和语音模型执行入口。云端执行回执的 billing_source 为 team_cloud_runtime。

## 本地验证

以下检查只使用本地 SQLite、合成账号、本地云平台替身和模拟的模型服务，不访问真实云平台或模型。

```powershell
.\.venv\Scripts\python.exe -m pytest apps/api/tests/test_runtime_gateway.py workers/shared/tests/test_runtime_gateway_worker.py -q
.\.venv\Scripts\python.exe -m pytest apps/api/tests/test_assistant_inference_worker.py apps/api/tests/test_multi_cli_adapters.py apps/api/tests/test_assistant_execution.py -q
```

第一条覆盖完整的首轮流程：发消息、创建云机、启动证明、Worker 注册、领取任务、经网关完成两轮推理并得到回答，以及归属、重放、撤销、中途停止、模型服务失败和调用上限。第二条确认自托管 Worker 的原有推理路径没有变化。

## 已知限制

- 真实模型服务下的首轮、限流和超时表现需要在正式域名下单独验证，不在本地检查范围内。
- 标志在云机注册时确定。之后才配置模型服务的，已有云机要等回收重建后才会使用网关；之后移除配置的，已有云机的每一轮都会以 `503` 结束，直到恢复配置。
- 只支持 OpenAI 兼容的非流式对话补全接口，且只使用一个模型。
- 用量按消息计入托管配额，token 数量只进入审计记录，不参与配额判断，也不是计费依据。
- 中途停止最迟在 2 秒内中断请求，模型服务可能已经对这次调用计量。
- 接口没有独立的请求频率限制。无效请求只做数据库查询，不会触达模型服务；公网部署仍建议在反向代理上按来源限流。
