# AgentHub 托管服务部署与回收

官网和托管控制台独立发布。官网负责介绍、分发以及指向已验证的控制台。托管服务负责账号、空间、模型调用、执行机和审计记录。已有自托管实例继续由原有 Compose 项目管理。

## 运行前提

使用 Linux、Python 3.11 以上、Docker Compose v2 和可访问的 HTTPS 域名。使用独立的服务账号、独立子网、默认拒绝入站的执行机网络。只为专用子网授予使用权限。不要给运行用户任务的虚拟机挂载任何服务账号。为控制服务开通所需的云机和模型权限，并核对条件生效的资源名、项目和区域。IAM 变更后先做真实创建、唤醒、删除演练。新建机器时需要的权限检查可能发生在父项目上，仅能读取同名实例并不代表可以创建。

默认文件为 `deploy/docker-compose.hosted.yml`。使用内置 Caddy 时同时加载 `deploy/docker-compose.hosted-tls.yml`。下面使用外部 HTTPS 代理，因此每条命令均带 `--edge external`。仅发布到本机 127.0.0.1 的 8090 端口。跨主机部署要限制来源、保留 WebSocket 升级和流式响应，并覆盖外部传入的转发头。不得将私网 Worker 路由直接转发给公网。

## 初始化与预检

```bash
sudo python3 scripts/hosted-deploy.py init --edge external --hosted-app-url https://app.myagenthub.dev
sudo python3 scripts/hosted-deploy.py check --edge external
sudo python3 scripts/hosted-deploy.py render --edge external --output-dir /var/lib/agenthub-hosted/preview
```

只运行一次 init。默认设置在 `/etc/agenthub-hosted/hosted.env`，文件权限为 0600。启动口令和加密密钥在服务器生成，备份时与数据一起保护。不要把该文件、容器完整环境或用户请求体写入构建产物。用 `AGENTHUB_HOSTED_APP_URL` 指定唯一 HTTPS 源，客户端构建与官网发布都使用同一个值。

先保持注册和云机关闭。预检后按需修改以下组别。

- 用户名模式显式设置 `AGENTHUB_HOSTED_REGISTRATION_METHOD=username`。用户名登录不提供邮箱找回。邮箱验证模式默认使用 `email_code`，配置 SMTP 和发件地址后才能开启。配置域名白名单时只允许用邮箱。详见 [账号和额度](HOSTED_IDENTITY.md)。
- 确认 `AGENTHUB_HOSTED_MAX_ACCOUNTS`、按来源每小时和每日注册上限。启用 `AGENTHUB_HOSTED_REGISTRATION_ENABLED=true` 才可注册。
- 使用现有 GPU 按需推理时选择 `AGENTHUB_HOSTED_GATEWAY_PROVIDER=local`，为控制服务和本地模型设置独立密钥。按 [按需推理配置](HOSTED_GATEWAY.md#按需推理) 保护专用入口并验证工具调用和空闲卸载。
- 选择 `AGENTHUB_HOSTED_GATEWAY_PROVIDER=vertex` 时仅控制服务会请求短期访问令牌。设置模型、项目 ID、区域和子网，先验证模型可用性与工具续接。使用其他 OpenAI 兼容服务可选择 `configured`。见 [模型网关](HOSTED_GATEWAY.md)。
- 设置 `AGENTHUB_CLOUD_RUNTIME_PROJECT_ID`、`AGENTHUB_CLOUD_RUNTIME_ZONE`、`AGENTHUB_CLOUD_RUNTIME_NETWORK` 和 `AGENTHUB_CLOUD_RUNTIME_SUBNETWORK`。发布工具从本地 Web 镜像直接计算 Linux Worker 的 SHA-256，发布、应用设置和回滚都会同步该值。通常留空 `AGENTHUB_CLOUD_RUNTIME_WORKER_PACKAGE_SHA256`，手工设置时必须与目标镜像一致，否则停止切换。仅在上述检查完成后打开 `AGENTHUB_CLOUD_RUNTIME_ENABLED=true`。
- 先设置较低的日任务上限、按成员并发和全站机器上限。停机保留期间仍然占机器名额并保留磁盘。全站云机或任务上限为 0 会暂停新任务且保留回收流程。详见 [弹性运行](HOSTED_RUNTIME.md)。
- 根据预检结果阻止 Web、TLS 及其他无关容器访问元数据地址。验证正确容器可取得服务身份、其他容器不可访问。不要输出令牌。

## 发布

从 Git 工作树执行时，工具读取当前提交。使用源码包时，在打包端记录完整提交号及压缩包 SHA-256，在服务器上核对摘要后再解压。将该提交号单独写入解压目录的 `.source-revision`，和源码一起限制为管理员可写。部署与备份记录会保存提交号。标记缺失或格式不合格时记录为 `unknown`。这个标记仅用于追溯版本，仍须单独验证包的来源与摘要。

```bash
sudo python3 scripts/hosted-deploy.py deploy --edge external --health-timeout 240
sudo python3 scripts/hosted-deploy.py status --edge external
sudo python3 scripts/hosted-deploy.py apply --edge external
sudo python3 scripts/hosted-deploy.py verify --edge external --require-registration --require-cloud --website-url https://myagenthub.dev
```

deploy 会构建镜像、在升级前保留回滚标签、备份已有 SQLite、执行迁移、验证健康状态和 Worker 入口。小规模单实例可使用 SQLite。外部 PostgreSQL 先做一致性备份并确认可恢复，再添加 `--confirm-external-db-backup`。只修改环境配置时用 apply。先单独验证控制台，再按 [官网发布](WEBSITE_DEPLOYMENT.md) 接入 `/?mode=register` 和 `/?mode=login`。verify 只执行只读检查，仍需一个真实的隔离测试账号发起任务，核对返回内容、状态、用量、停机、唤醒和到期删除。记录版本和结果，不记录凭据。

## 回滚与退出

托管部署保留上一组镜像和升级前的备份。若要将数据库降至引入模型策略之前的版本，先核对策略和依赖。SQLite 和 PostgreSQL 在存在配置过的策略时都会阻止降级，避免静默丢弃。SQLite 重新创建表时也会拒绝移除自定义触发器或破坏引用策略列的视图。此时优先保留现有数据库并按兼容版本恢复应用，或在隔离环境中验证升级前的备份。

应用回滚优先保留数据并切换已备份镜像。托管表含账号或使用记录时拒绝删表。云机租约表含任意记录时也会拒绝降级，防止失去回收线索。回滚前先停止接收新任务并保持回收器运行，核对实例和磁盘清单。需要恢复旧数据库时先离线备份当前数据库与密钥，避免覆盖后续产生的用户数据。

```bash
sudo python3 scripts/hosted-deploy.py backup --edge external
sudo python3 scripts/hosted-deploy.py rollback --edge external --data keep
sudo python3 scripts/hosted-deploy.py decommission --edge external --stage drain
gcloud compute instances list --filter='labels.managed-by=agenthub'
gcloud compute disks list --filter='labels.managed-by=agenthub'
sudo python3 scripts/hosted-deploy.py decommission --edge external --stage stop --confirm-no-cloud-machines
```

按故障类型选择回滚或退出。回滚前保存当前环境配置和数据库。默认优先保留数据，旧版不能兼容新结构时暂停写入并评估变更，只有在确认数据损失范围和恢复点后才指定 `--data restore --backup-id`。外部数据库走自身恢复机制。

退出时先停止新任务，保持云机开关开启直至 drain 成功。按项目和标签复查实例与磁盘，并确认归属和剩余静态地址。只有全部回收后才执行 stop。保留控制面数据卷、配置和备份，除非明确要永久删除。清理独立网络、专用权限和地址前确认无其他使用者，维护期间临时的防火墙规则应随发布结束撤销。
