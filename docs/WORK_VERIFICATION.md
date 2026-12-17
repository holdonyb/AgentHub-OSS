# 团队任务的自动验证与合并复验

目标是让下一位接手人能判断，哪个任务版本产生了哪个提交，哪些条件有机器证据，谁确认了剩余条件，批准后代码或授权有没有变。

## 一次实际交付

1. 在 Web 的团队工作区创建任务。把验收条件分行填写，在「自动检查」里为可执行的条件选检查方式。每项任务最多 64 条条件，其中最多 16 条自动检查。没有选检查的条件保留人工验收。保存只会建立任务。
2. 在 Agent 池为项目授权现有的执行身份，按角色设模型。先让 Worker 在已注册的仓库根目录准备工作区。准备时应有干净的 Git 提交、正确的 origin 和完整历史。
3. 制订执行计划并明确启动。选过自动检查时，界面会追加一个只读的「自动验证」步骤，依赖前面的工作。服务端要求恰好一个受控的 test 步骤，直接或间接依赖全部写步骤。普通聊天回复无法替代它。
4. 默认按依赖顺序执行。对相互独立的步骤可以勾选并行。Web 每次请求两个步骤，同一 Run 最多四个活动租约。只有带检查的受控计划中的 implement、plan、research 和 review 可并行。准备不同的工作目录，优先用独立的 Git worktree。同机路径重叠会阻止重复派工。验证、审批和发布分别处理。
5. 改动必须提交。多个目录产生的提交需要先由集成人员合到同一个候选提交，确保各写步骤的提交都是其祖先。可保持连续派工关闭，准备好候选提交再派发验证。系统不会替你解决分支冲突、推送或发布。
6. 在「执行与验收记录」检查运行身份、请求模型、每次尝试、失败原因和产物。在「验收证据包」检查候选提交、退出码、耗时和摘要。完整性校验只证明内容匹配。失败或缺失的自动条件阻止交付，不能用人工勾选覆盖。修正后重新执行。人工条件需逐项确认，再提交审查。
7. 原生端从「团队」进入目标和任务，查看证据并按权限批准或退回。Windows 桌面客户端读取所连接服务的 Web 界面。所有端使用同一任务版本和审批记录。旧版本或权限变化时刷新后重看证据。
8. 合并者在已批准的候选提交上重新检查当前主分支，参见下文。验收通过表示这份交付获得批准，仓库合并和生产发布仍是独立操作。

## 检查的含义

创建任务时可随 `acceptance_criteria` 传入以下字段。键按条件顺序从 1 开始，自动映射随任务修订冻结。协议只接受已注册的检查名，不接受任意命令、路径、参数和环境变量。相同检查在一次验证中运行一次。

```json
{
  "acceptance_criteria": ["改动无 Git 空白错误", "没有新增受限路径", "手机上能看清交付说明"],
  "verification_contract": {"criterion-1": "git_diff", "criterion-2": "sensitive_paths"}
}
```

| 检查 | 实际判断 | 运行仓库提供的代码 |
|---|---|---|
| `git_diff` | Git 对基线和候选提交执行 `diff --check`，检测空白错误和冲突标记 | 否 |
| `sensitive_paths` | 检查新增或改动的文件名和目录名，例如私钥、凭据目录和 .env。不会扫描文件内容 | 否 |
| `python_syntax` | 递归编译仓库中的 Python 源文件，跳过 .git | 否 |
| `pytest` | 用 Worker 的 Python 执行 `-I -m pytest -q` | 是 |
| `unittest` | 执行 `-I -m unittest discover`，发现零个测试也失败 | 是 |
| `npm_test`、`npm_build`、`npm_typecheck` | 根目录需提交 package-lock.json。先执行 `npm ci --ignore-scripts --no-audit --no-fund`，再执行对应的 npm run 脚本 | 是 |

Worker 核验派工签名、身份、租约、根目录、远端指纹、基线和写步骤提交。在临时目录中本地克隆，不用硬链接。拒绝带符号链接或子模块的候选树。检查前后验证原目录仍干净且 HEAD 一致。单命令最多 600 秒，整个检查最多 3600 秒，也受派工时限和租约约束。超时、取消、超出输出限制、候选变化都不能得到成功结论。

Worker 只返回受限的结构化结果。服务端按冻结的检查集合、退出码和超时状态生成结论。检查结果中的输出摘要用来比对，无法还原原始 stdout 或 stderr。查看原会话仍需该会话的访问权。团队任务可见性不会自动打开私人会话或目录。执行者必须信任安装的 Worker 和它所在的主机，签名无法证明被攻陷的主机诚实执行了检查。

## 部署准备

先备份数据库，按项目部署流程升级到 Alembic `0032_verification_and_model_policy`，更新 API 和实际执行任务的 Worker，再部署 Web。按所需范围配置服务端。以下为团队工作区示例，连续调度先关闭。

```dotenv
AGENTHUB_RUNTIME_FABRIC_ENABLED=true
AGENTHUB_WORK_GRAPH_ENABLED=true
AGENTHUB_WORK_GRAPH_V2_API_ENABLED=true
AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_API_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED=true
AGENTHUB_ORGANIZATION_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_SCHEDULER_ENABLED=false
```

- 检查实际 Worker 心跳里的 `work_execution_verification_v1` 和受控执行能力。运行项目测试还需 `work_execution_project_tests_v1`，而且目标根目录必须在该机器本地的信任清单内。只授予推理权限的身份不会因为更新而获得执行或读写文件权限。
- Linux 需要可委派的 cgroup v2 子树和 `AGENTHUB_WORK_EXECUTION_CGROUP_ROOT`，Windows 使用 Job Object。缺少进程回收能力的机器不能承接受控步骤。详见 [执行与取消](WORK_EXECUTION.md)。
- 项目测试脚本能使用运行账户具备的文件系统与网络权限。把它们放到低权限的独立账户或隔离环境，移除无关凭据，限制网络和资源。工作树、临时副本和进程回收都无法单独提供完整的恶意代码隔离。安装项目所需 Python 依赖，检查 npm 源的访问范围。
- 下面两项是各自独立的本地授权。缺省都关闭。只填准确的绝对路径 JSON 数组。合并复验机器运行项目脚本时也要单独授权。

```dotenv
AGENTHUB_TRUSTED_VERIFICATION_ROOTS=["/srv/team/review"]
AGENTHUB_AUTO_COMMIT_WORKTREES=["/srv/team/write-01"]
```

自动提交仅适用于显式列出的专用 linked worktree 和 `agenthub/` 分支。只接受 1 至 512 个改动路径，拒绝敏感路径及不支持的文件类型。按检查过的 Git 树创建本地提交，更新分支前核对旧提交。普通 checkout 不会获得自动提交能力。不要把人正在编辑的目录配置为专用目录。

## 按角色选择模型

Agent 配置里的 `model_policy` 可按下例填写。示例值需替换成该身份真实可用的模型标识。一个供应商下的配置只用于这个 Agent。跨供应商分工通过不同的 Agent 和授权完成。

```json
{
  "model_policy": {
    "default_model": "default-id",
    "role_models": {
      "planner": "planning-id",
      "implementer": "coding-id",
      "reviewer": "review-id",
      "verifier": "analysis-id"
    }
  }
}
```

优先采用角色配置，其次为默认模型，两者均缺失时才使用已有的 `fallback_models` 首项。确定性自动检查本身不调用模型。协调与交接沿用组织任务机制。派工记录反映请求的模型，供应商最终实际使用的模型需由供应商确认。登录、订阅范围、容量和限额由供应商决定。不要让账户轮换掩盖错误。

Codex 明确报告模型满载时，受控执行记录 `WORK_PROVIDER_AT_CAPACITY`，可以等待后重试，或由获授权的操作者明确选择可用模型再执行。诊断兼容 CLI 时可在专用进程中设置 `AGENTHUB_WORK_CODEX_IGNORE_USER_CONFIG=1`。该选项默认关闭，保留当前登录，并按步骤重新声明审批与沙箱模式。不要借此绕过组织策略。

## 合并复验

有 `work.review` 权限的合并者从安全存储为当前进程注入 `AGENTHUB_ACCESS_TOKEN`，使用安装了本版 Worker 和协议包的环境。确认服务器可信，工作区是有权限读取远端的完整仓库，HEAD 对应已经批准的候选提交。多空间账户显式指定 `--space`。

```sh
python -m agenthub_worker.merge_check --server https://hub.example.org --space SPACE_ID --task TASK_HEAD_ID --workspace /srv/team/review
```

命令从 `GET /api/work-graph/v2/tasks/{task_head_id}/merge-check` 读取批准记录。校验目标版本、证据摘要、授权和工作区绑定。直接读取远端 `refs/heads/main`，要求候选提交包含原始基线、全部写步骤和当前主分支。相对当前 main 重跑原检查，再读取审批与 main。两次读取不一致就停止。

成功时退出码为 0，JSON 回执含 main、candidate、approval_id、run_id 和检查结果。把这组确切提交交给受保护分支的合并入口，合并时再次校验主分支仍指向回执里的 main，且待合入的头提交仍等于 candidate。工具本身不会修改远端，也不能单独阻止其他入口绕过检查。主分支前进或候选内容变动后，重新集成和验证。有新候选提交时需重新审批。

## 回退和验收

关闭连续调度，停止新派工，取消或等待现有租约结束，确认无残留进程再回退应用。移除独立目录的本地授权并重启 Worker。保留审批与证据记录。数据库降级会删除模型策略列，须先导出策略并验证备份可恢复。

最低验收包括通过、失败、超时、取消、重复回执、授权撤销后再授予、并发写目录冲突、旧审批和 main 前进。真实 CLI 与跨机器流程见 [验收工具](../scripts/acceptance/README.md)。使用专门的测试工作区，避免把生产会话或凭据放进测试样本。

### 本地回归

在仓库根目录安装项目依赖，使用项目虚拟环境。运行 `python -m pytest apps/api/tests workers/shared/tests -q`，以及 `npm run web:test`、`npm run web:build`、`npm run mobile:native:typecheck`、`npm run mobile:native:test`、`npm run desktop:test`。旧库恢复演练需要 Git 工作树或带来源证明的快照。单独的解压目录不能证明来源。覆盖 Linux 的脚本用例需在 Linux 环境运行。

PostgreSQL 集成测试从 `AGENTHUB_TEST_POSTGRES_URL` 读取**专用测试服务器**的连接地址。测试角色需能创建和删除自己的临时数据库。每个修改结构的测试使用独立的随机库，结束后释放，避免触发器的暂存表影响后续迁移。不要配置生产服务器。连续跑完整回归时，单独核对性能测试和临时数据库回收结果。
