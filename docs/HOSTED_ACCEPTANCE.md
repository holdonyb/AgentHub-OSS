# AgentHub 托管交付验收

来源为产品负责人迭代要求，保留自托管、已有设计与工作成果，交由 Devin Fable 5.2 XHigh 完成官网和前后端产品化。

## P1 官网与下载入口

官网保留品牌和已有自托管用户路径。中英文导航、注册、登录、下载、安装、版本、媒体页面、首屏产品体验、辅助功能、手机与桌面全链路可用，无虚假价格、链接、安装或上线承诺。

核验项为 responsive-site、links-and-downloads。

## P2 托管注册与租户隔离

用户在托管入口完成注册、验证、自动建个人空间、登录和再次使用。保留自托管初始化和邀请。无全局管理员提权，租户数据隔离，防滥用，禁用时有真实回退。

核验项为 signup-and-login、tenant-isolation。

## P3 配额和用量

按人和空间控制可用模型、并发、云机、用量和预算，服务端强制、幂等记账、可查可审计。未接支付时不得收款或伪造套餐。

核验项为 enforced-limits、usage-ledger。

## P4 弹性云机生命周期

注册、登录和浏览不创建云机。首次真实任务自动申请，每位成员在工作区中隔离，防重复。执行中保活，空闲停机，保留到期彻底删除，再用恢复或重建。异常、重启、取消、外部删除及失败均可回收，禁止无任务自行复活。

核验项为 first-use-and-retry、idle-wake-delete、failures-and-orphans。

## P5 安全执行与可观察协作

云机安全接入、最小权限、模型凭据隔离、可执行真实任务。保留不同 Agent 分工、任务透明 session、可审计交接和明确授权后 Worker/MCP 才可访问本地文件。

核验项为 scoped-runtime、sessions-and-grants。

## P6 注册后首次任务

网页和下载后的客户端可直接进入托管模式并发送任务，无需手填服务器或自建 Worker。提供启动、执行、失败、重试、配额、关停、再用和结果状态，保留现有 UI 和本地模式。

核验项为 client-entry、first-turn-flow。

## P7 验证与发布准备

数据库升级、兼容、官网与前后端构建、自动化回归、发布、HTTPS、权限收窄、云资源核验和回滚方案均可重复。

核验项为 regression-and-build、deployment-and-rollback。

## P8 外部验证

正式域名 HTTPS 下验证注册、可用模型的真实首轮、停启和无残留回收，验证分发客户端安装。外部结果单列证据。

核验项为 live-https-signup、real-model-and-reclaim、installed-client。
