# 托管注册、租户隔离与云端配额

这份文档说明托管模式下的账号注册、个人空间、配额与用量记录，以及运营方需要配置和知道的约束。自托管安装不受影响：两个开关默认关闭，初始化管理员和邀请仍是自托管创建账号的方式。

## 选择注册方式

默认使用 `AGENTHUB_HOSTED_REGISTRATION_METHOD=email_code`。邮箱必须经过一次性验证码确认。下文涉及 SMTP、验证码和邮箱白名单的要求适用于这种方式。

也可以显式启用 `AGENTHUB_HOSTED_REGISTRATION_METHOD=username`。此时状态接口会额外返回 `username_registration=true` 和 `verification_required=false`。客户端向注册或登录接口提交 username 和 password。用户名以英文字母开头，允许 4 到 32 位字母、数字、短横线和下划线，忽略大小写。密码至少 12 位。此模式没有邮箱找回，不能同时配置域名白名单。服务端只在保留的 id.agenthub.example 命名空间生成内部标识，不向该地址发信，不设置邮箱验证时间。既有邮箱账号仍可用邮箱登录。

两种方式复用账号总数、来源每小时和全站每日限额。用户名模式对成功注册计数，使用带密钥的来源摘要，在后续注册时清除一小时前的摘要。两种方式均创建独立个人空间，不授予平台管理角色。邀请只能供已有账号使用，用户名账号接受邀请时使用账号页面中的完整内部标识。

## 开启方式

托管模式分两层开关，均需显式设置。

| 设置 | 默认值 | 作用 |
| --- | --- | --- |
| `AGENTHUB_HOSTED_ENABLED` | `false` | 开启托管模式。配额、个人空间隔离和托管下的邀请规则随之生效。 |
| `AGENTHUB_HOSTED_REGISTRATION_ENABLED` | `false` | 开放邮箱验证注册。需要先开启托管模式并配置发信。 |

只开第一层时，已有账号可以登录和使用，新账号无法创建。两层都关闭即回到自托管行为，注册接口返回 `HOSTED_REGISTRATION_DISABLED`，客户端据此显示登录和邀请入口。

建议先用 `AGENTHUB_BOOTSTRAP_TOKEN` 初始化运营方自己的管理员，再开放注册。初始化接口在已有任何账号后即关闭，这一点与自托管相同。托管模式下必须显式配置这个令牌才能初始化：未配置时服务每次启动生成的临时令牌只会写进日志，托管部署不接受它，接口返回 `BOOTSTRAP_TOKEN_REQUIRED`。

## 发信配置

验证码只通过显式配置的 SMTP 发出，没有内置或默认的发信服务。开放注册而缺少配置时，服务拒绝启动。

| 设置 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENTHUB_SMTP_HOST` | 空 | SMTP 服务器地址，开放注册时必填。 |
| `AGENTHUB_SMTP_PORT` | `587` | 端口。 |
| `AGENTHUB_SMTP_SECURITY` | `starttls` | `starttls`、`ssl` 或 `none`。生产环境不接受 `none`。 |
| `AGENTHUB_SMTP_USERNAME` / `AGENTHUB_SMTP_PASSWORD` | 空 | 需要认证时成对填写。 |
| `AGENTHUB_SMTP_FROM` | 空 | 发件人，例如 `AgentHub <no-reply@example.com>`，开放注册时必填。 |
| `AGENTHUB_SMTP_TIMEOUT_SECONDS` | `10` | 单次发信超时。 |

生产环境的托管模式还要求 `AGENTHUB_COOKIE_SECURE=true` 和长度不少于 32 位的 `AGENTHUB_SECRET_ENCRYPTION_KEY`。验证码和请求来源只保存带密钥的哈希，密钥变更后尚未使用的验证码随之失效。

## 注册流程

1. 客户端不带凭据读取 `GET /api/auth/hosted`，得到 `enabled`、`registration_enabled`、`cloud_enabled`、`verification_required` 四个布尔值。托管模式关闭时四项均为 `false`。
2. `POST /api/auth/register/request` 提交 `{email}`。只要请求被受理，返回内容完全相同：`ok`、`message`、`expires_in_seconds`、`resend_after_seconds`。邮箱是否已注册、是否在冷却期内都不会体现在响应里。
3. 用户收到 6 位验证码。验证码默认 10 分钟内有效，只能使用一次，新验证码发出后旧验证码立即作废。
4. `POST /api/auth/register` 提交 `{email, password, code}`。成功后写入与登录相同的会话和 CSRF Cookie，返回与登录相同的 `{user, csrf_token, space}`。

注册成功时，账号、个人空间、空间成员关系、资源授权初始化和首个会话在同一个事务里提交。任何一步失败都不会留下半个账号，验证码也保持可用。

密码要求 12 到 256 个字符。邮件在响应返回后发送，响应耗时与邮箱是否已注册无关。发信失败会记录在验证码记录的 `delivery` 字段和服务日志中，用户过了冷却期可以重新获取。

### 注册接口的错误

| 状态码 | `code` | 含义 |
| --- | --- | --- |
| 404 | `HOSTED_REGISTRATION_DISABLED` | 未开放注册，使用登录或邀请。 |
| 403 | `HOSTED_EMAIL_DOMAIN_NOT_ALLOWED` | 邮箱域名不在允许范围内。 |
| 429 | `HOSTED_VERIFICATION_RATE_LIMITED` | 同一来源一小时内请求过多。 |
| 503 | `HOSTED_VERIFICATION_UNAVAILABLE` | 全站当日验证邮件已达上限。 |
| 503 | `HOSTED_REGISTRATION_FULL` | 账号数已达上限。 |
| 400 | `HOSTED_VERIFICATION_INVALID` | 验证码错误、过期、已使用，或尝试次数用完。几种情况不作区分。 |

## 账号与空间

注册账号的全局角色固定为 `viewer`，在自己的个人空间里是 `owner`。空间角色只在该空间内有效，注册不会产生全局管理员，数据库为空时的第一位注册者也一样。

每个注册账号有一个私有的个人空间。个人空间不会被当作部署的默认空间：数据库里还没有任何空间时，第一次注册会先建立一个没有成员的平台默认空间，再建立个人空间。全局 Worker 注册令牌登记的机器、启动时归并的无归属记录都落在平台默认空间，注册用户看不到它们。

一个邮箱对应一个账号。`name+tag@example.com` 这类子地址与 `name@example.com` 视为同一个邮箱，Gmail 地址另外忽略点号。

托管模式下，邀请用于让已验证的账号加入空间。尚未注册的邮箱接受邀请时会得到 `HOSTED_VERIFIED_ACCOUNT_REQUIRED`，注册并验证后再用同一个邀请加入即可。邀请不能绕过注册配额。自托管模式下邀请照旧可以直接创建账号。

## 防滥用

未登录的请求不会产生云机或模型开销，唯一的外部成本是验证邮件，由下面几层限制约束。

| 设置 | 默认值 | 范围 |
| --- | --- | --- |
| `AGENTHUB_HOSTED_VERIFICATION_RESEND_SECONDS` | `60` | 同一邮箱两次发信的最短间隔。 |
| `AGENTHUB_HOSTED_VERIFICATION_EMAIL_HOURLY_LIMIT` | `5` | 同一邮箱每小时的验证码数。 |
| `AGENTHUB_HOSTED_VERIFICATION_IP_HOURLY_LIMIT` | `10` | 同一来源地址每小时的验证码数。 |
| `AGENTHUB_HOSTED_VERIFICATION_DAILY_LIMIT` | `1000` | 全站 24 小时内的验证码数，设为 `0` 即停止发信。 |
| `AGENTHUB_HOSTED_VERIFICATION_MAX_ATTEMPTS` | `5` | 每个验证码允许的输入次数。 |
| `AGENTHUB_HOSTED_VERIFICATION_CODE_TTL_SECONDS` | `600` | 验证码有效期。 |
| `AGENTHUB_HOSTED_MAX_ACCOUNTS` | `500` | 注册账号总数上限。 |
| `AGENTHUB_HOSTED_ALLOWED_EMAIL_DOMAINS` | 空 | 允许注册的邮箱域名，留空表示不限。 |

这些限制记录在数据库里，多个 API 进程之间一致。同一邮箱触发的限制不会改变响应，只是不再发信。两个注册接口同时受现有登录限流（`AGENTHUB_LOGIN_RATE_LIMIT_*`）约束。托管模式下创建空间和创建邀请另受 `AGENTHUB_MUTATION_RATE_LIMIT_*` 约束。

来源地址取自直连地址，只有请求来自 `AGENTHUB_TRUSTED_PROXY_IPS` 中的反向代理时才采信 `X-Forwarded-For`。部署在反向代理之后必须正确配置这一项，否则所有用户会共用同一个来源额度。

验证码记录保留 48 小时后清理。

## 云端配额

配额在服务端强制执行，对所有人一视同仁，空间角色不能绕过。每一项都有四个范围，取其中最严格的一个。

| 范围 | 云机数量 | 每周期任务数 |
| --- | --- | --- |
| 成员在某个空间内 | `AGENTHUB_HOSTED_MEMBER_MACHINE_LIMIT`（`1`） | `AGENTHUB_HOSTED_MEMBER_TURN_LIMIT`（`100`） |
| 账号在所有空间合计 | `AGENTHUB_HOSTED_ACCOUNT_MACHINE_LIMIT`（`2`） | `AGENTHUB_HOSTED_ACCOUNT_TURN_LIMIT`（`200`） |
| 空间内所有成员合计 | `AGENTHUB_HOSTED_SPACE_MACHINE_LIMIT`（`5`） | `AGENTHUB_HOSTED_SPACE_TURN_LIMIT`（`500`） |
| 全站 | `AGENTHUB_HOSTED_GLOBAL_MACHINE_LIMIT`（`20`） | `AGENTHUB_HOSTED_GLOBAL_TURN_LIMIT`（`5000`） |

其他设置：

| 设置 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENTHUB_HOSTED_CLOUD_BACKENDS` | `codex` | 允许在云端使用的执行端。开启云机时必须包含 `AGENTHUB_CLOUD_RUNTIME_BACKEND`。 |
| `AGENTHUB_HOSTED_CLOUD_PROFILES` | `default` | 允许的云机配置名。 |
| `AGENTHUB_HOSTED_USAGE_PERIOD` | `month` | 任务额度的周期，`month` 或 `day`，按 UTC 计算。 |
| `AGENTHUB_HOSTED_MEMBER_CONCURRENT_TURNS` | `2` | 成员在一个空间内同时进行的云端任务数。 |
| `AGENTHUB_HOSTED_SPACE_CONCURRENT_TURNS` | `8` | 一个空间内同时进行的云端任务数。 |

几条需要了解的规则：

- 云机只要还没有被标记为已删除，就占用一个名额，包括启动中、已停机保留和失败待回收的云机。保留期结束、云机删除后名额释放。
- 一个任务只记一次用量。同一个任务重试不会再扣额度。
- 成员已经有云机时可以继续使用它，新任务仍要有额度才能开始。
- 把全站云机上限或全站任务上限设为 `0`，托管云端执行立即暂停，`GET /api/auth/hosted` 的 `cloud_enabled` 同时变为 `false`。关闭 `AGENTHUB_CLOUD_RUNTIME_ENABLED` 则停止一切云机操作。
- 并发按仍在处理中的任务回合计算。

### 用量查询

`GET /api/auth/usage` 需要登录，返回当前成员在当前空间的数据：

```json
{"active_machines": 0, "machine_limit": 1, "turns_used": 3, "turn_limit": 100}
```

`GET /api/auth/usage/ledger` 返回用量记录，每条包含任务编号、成员、配置、执行端、周期和时间。默认只列出本人在当前空间的记录；空间的管理员和所有者可以用 `scope=space` 查看本空间全部成员的记录。两个接口都只回答调用者所在的空间，托管模式关闭时返回 `HOSTED_DISABLED`。

### 配额错误

| 状态码 | `code` | 含义 |
| --- | --- | --- |
| 429 | `HOSTED_TURN_LIMIT_REACHED` | 任务额度用完。 |
| 429 | `HOSTED_MACHINE_LIMIT_REACHED` | 云机数量达到上限。 |
| 429 | `HOSTED_CONCURRENCY_LIMIT_REACHED` | 同时进行的任务过多。 |
| 403 | `HOSTED_BACKEND_NOT_ALLOWED` / `HOSTED_PROFILE_NOT_ALLOWED` | 执行端或配置未开放。 |
| 403 | `HOSTED_CLOUD_FORBIDDEN` | 调用者不是该空间有操作权限的成员。 |
| 503 | `HOSTED_CLOUD_PAUSED` | 运营方暂停了云端执行。 |
| 409 | `HOSTED_TURN_CONFLICT` | 任务编号已记在其他成员或其他配置名下。 |
| 422 | `HOSTED_TURN_INVALID` | 任务编号为空或超过 128 个字符。 |

额度类错误带有 `scope`，取值 `member`、`account`、`space` 或 `global`。前三种同时带有 `limit` 和 `used`。全站范围的错误不带数字，避免泄露其他租户的总量。

这里的配额是用量上限，不是计费。系统不收款，不生成账单，也没有套餐。

## 与云机运行时的约定

`app/hosted_quota.py` 提供两个同步函数，供云机运行时调用。两者都通过 `HTTPException` 报错，不提交事务，托管模式关闭时直接返回。

```python
check_cloud_capacity(db, actor, settings, *, profile: str, backend: str)
reserve_cloud_turn(db, actor, settings, *, turn_id: str, profile: str, backend: str)
```

- 创建或重新启用云机租约之前调用 `check_cloud_capacity`，并在同一个事务里写入租约后再提交。函数持有的锁到提交时释放，全站上限靠这一点在并发下保持准确。
- 任务被受理之后、任何云厂商操作之前调用 `reserve_cloud_turn`，与受理任务在同一个事务里提交。`turn_id` 使用管家回合的 `turn_id`，重试时传同一个值。
- 任一函数报错时回滚当前事务，不要继续创建云机或排队任务。
- 租约删除后把 `lifecycle_state` 置为 `deleted`，名额即释放。失败状态的租约在确认云机已删除之前继续占用名额。
- 已受理但云机尚未建立的任务会保留名额 10 分钟。在这段时间内完成租约创建，或再次调用 `reserve_cloud_turn` 续期。

## 数据表与升级

迁移 `0034_hosted_identity_and_quota` 只新增三张表，不改动任何已有的表：

| 表 | 内容 |
| --- | --- |
| `hosted_accounts` | 注册账号、对应的个人空间和邮箱验证时间。 |
| `hosted_email_challenges` | 验证码的哈希、尝试次数、有效期和发信结果。 |
| `hosted_usage_ledger` | 每个云端任务一条用量记录。 |

自托管安装升级后这三张表为空，行为不变。应用启动时也会自动建立缺失的表，迁移会接受已经由启动流程建好的表，并拒绝结构不完整的表。

回滚托管模式只需要关闭两个开关，已有账号和空间继续可用。存在注册账号或用量记录时，迁移拒绝降级，避免丢失这些记录。

## 已知限制

- 没有自助找回密码。忘记密码的账号目前需要运营方处理。
- 没有账号注销和个人空间删除的接口。
- 每个账号可以创建的空间数量没有总量上限，只有创建频率限制。云机和任务的开销由账号范围的配额约束。
- 托管模式限制未计量的管家和语音模型调用。若启用单独的语音转写服务，需要另外限制其用量。
- 请求频率限制保存在单个进程的内存中。多进程或多实例部署需要在反向代理上另设限流。验证码相关的限制保存在数据库里，不受此影响。
- 全局角色为 `admin` 的旧账号在所加入的空间里可以读取全部任务记录，这是自托管时期的既有行为。托管模式下无法再产生这样的账号。
- 多用户部署应使用 PostgreSQL。SQLite 下所有写入串行，注册和配额判断会相互等待。
