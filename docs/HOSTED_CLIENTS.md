# AgentHub 托管分发客户端

本文说明桌面端、原生移动端和 Capacitor Android 端如何在发布时接入一个受信任的托管控制台，让新用户下载后直接注册并开始工作。未设置托管地址时，三个客户端的行为与自托管版本完全一致。

对应验收项为 `docs/HOSTED_ACCEPTANCE.md` 的 P6（client-entry）。真机与安装包验证属于 P8，不在本文的结论范围内。

## 覆盖范围

| 客户端 | 路径 | 托管模式下的首次使用 |
| --- | --- | --- |
| 桌面端（Windows、macOS，Electron） | `apps/desktop` | 首次启动直接打开托管 Web 控制台的注册页，注册、首个任务都在已登录的控制台内完成 |
| 原生移动端（Expo，Android 与 iOS） | `apps/mobile-native` | 首次启动直接进入原生注册页；登录后可从应用内打开 Web 控制台发出首个云端任务 |
| Capacitor Android | `apps/mobile` | 首次启动直接在 WebView 内打开托管 Web 控制台的注册页 |

三个客户端是不同的制品，任何一个通过验证都不能代表另外两个。

## 构建变量

唯一的输入是发布时的环境变量 `AGENTHUB_HOSTED_APP_URL`。它是可选的，仓库不内置任何默认地址。

取值必须同时满足：

- 协议为 `https://`
- 只包含源（origin），不带账号、路径、查询参数或片段；末尾的 `/` 会被去掉
- 主机是公开 DNS 域名，不能是 IP 字面量或单段主机名
- 不属于保留域名：`example.com`、`example.net`、`example.org` 及其子域，以及 `.example`、`.invalid`、`.test`、`.localhost`、`.local`、`.internal`

校验通过后统一写成小写主机、不带末尾 `/` 的规范形式，非默认端口会保留。校验失败时构建立即终止，错误信息不回显原始取值。变量未设置或为空白时不嵌入任何地址。

规则只有一份定义：构建期使用 `packages/client-core/hosted-app-url.cjs`，运行期使用 `packages/client-core/src/index.ts` 的 `normalizeHostedAppUrl`、`apps/desktop/src/main/hostedDistribution.ts` 和 `AgentHubHostedUrl.java`。它们共用 `packages/client-core/hosted-app-url.fixtures.json` 中的用例；部署脚本 `scripts/hosted-deploy.py` 也用同一份用例校验，保证服务端不会接受客户端会拒绝的地址。

### 构建命令

PowerShell：

```powershell
$env:AGENTHUB_HOSTED_APP_URL = "https://<托管控制台主机>"
npm run desktop:package:win
npm run mobile:native:build:android
npm run web:build
npm run mobile:build:release
```

bash：

```bash
export AGENTHUB_HOSTED_APP_URL="https://<托管控制台主机>"
npm run desktop:package:mac
npm run mobile:native:build:android
npm run mobile:native:build:ios
```

自托管发行版不设置这个变量，其余命令不变。

### 各客户端的嵌入方式

| 客户端 | 嵌入位置 | 构建期保护 |
| --- | --- | --- |
| 桌面端 | `apps/desktop/dist/hosted-distribution.json`，随 `dist/**/*` 打进安装包 | `scripts/hosted-distribution.mjs` 在 electron-builder 之前执行：有值则写入，无值则删除旧文件，避免自托管安装包继承上一次托管构建的地址 |
| 原生移动端 | Expo 配置的 `extra.agenthub.hostedAppUrl` | `app.config.ts` 校验；构建脚本把规范值同时传给 `expo prebuild` 和 Gradle；`scripts/verify_android_hosted.py` 读取 APK 内的 `assets/app.config`，与构建变量不一致即失败，包括“未设置变量却嵌入了托管地址”的情况 |
| Capacitor Android | 生成的字符串资源 `agenthub_hosted_app_url` | `scripts/build-apk.mjs` 校验并把规范值传给 Gradle；`android/app/build.gradle` 再次检查，只接受规范形式 |

补充说明：

- 桌面安装包只读取嵌入文件，运行时环境变量不会被当作托管地址。未打包的开发运行（`npm run desktop:start`）会读取 `AGENTHUB_HOSTED_APP_URL`，便于本地联调，取值同样经过校验。
- 原生移动端的 Expo 配置在 Gradle 构建阶段生成，所以变量必须在整个构建过程中都存在。请使用仓库的构建脚本，不要只在 `expo prebuild` 时设置。原有的 Android 运行时校验（`verify_android_runtime.py`、`gradle.properties` 强制写入）保持不变。
- 直接用 Gradle 或 Android Studio 构建 Capacitor 工程时，`AGENTHUB_HOSTED_APP_URL` 必须已经是规范形式，否则 Gradle 会拒绝构建。
- 更换托管地址需要重新构建并发布安装包。

## 启动时的地址选择

所有客户端都遵循同一条原则：用户或运维的显式选择优先于嵌入的托管地址。

桌面端的优先级从高到低：

1. 启动参数 `--url=`
2. 环境变量 `AGENTHUB_DESKTOP_URL`
3. 环境变量 `AGENTHUB_PUBLIC_BASE_URL`
4. 用户保存的自托管服务器
5. 嵌入的托管控制台
6. 首次启动的服务器设置窗口

移动端的优先级：用户保存的服务器，其次是嵌入的托管地址，最后是服务器设置页。

因此升级到带托管地址的新版本后，已有的自托管配置、登录会话和使用记录都不会受影响。

## 首次使用流程

### 桌面端

- 全新安装时直接加载 `https://<托管控制台>/?mode=register`。控制台第一次成功加载后（加载失败或返回 HTTP 错误不算），客户端在本机配置文件中记下一个标记，之后的启动不再附带 `mode`，由控制台按登录状态决定显示内容。
- 登录状态保存在 Electron 的默认会话中，重启后继续有效。
- 菜单和托盘中的“服务器设置”保留。托管发行版的设置窗口会说明当前连接的是云端还是自托管服务器，并在使用自托管服务器时提供“改用 AgentHub 云端”。
- 控制台加载失败时显示本地的重试页面，提供“重新连接”和“服务器设置”。这一页对自托管用户同样生效。
- Island 窗口不附带 `mode`。

### 原生移动端

- 全新安装时跳过服务器设置页，直接显示注册表单：邮箱、邮箱验证码、密码。该设备登录过托管账号之后，默认显示登录表单。两种模式可以随时切换。
- 登录页打开时读取 `GET /api/auth/hosted`：
  - 未开放注册或托管模式关闭时，只显示登录表单并给出说明
  - `verification_required` 为 `false` 时不显示验证码一步
  - 无法连接时显示重试，登录表单仍可使用
- 验证码的重发等待时间以服务端返回的 `resend_after_seconds` 为准。
- 注册成功后服务端下发的会话与登录完全相同，应用直接进入主界面。
- 登录页保留“自托管”入口，进入服务器设置页；设置页提供“使用 AgentHub 云端”返回。
- 登录前的更新检查与客户端下载入口保持不变。
- 托管服务声明支持云端执行（`cloud_enabled`）时，主界面顶部会出现一次“开始第一项工作”提示，点击后在系统浏览器打开 `https://<托管控制台>/?mode=login`。“我的”页面长期保留“网页控制台”入口。

### Capacitor Android

- 全新安装时直接在 WebView 中加载 `https://<托管控制台>/?mode=register`，页面真正加载成功后（加载失败或返回 HTTP 错误不算）记下标记，之后不再附带 `mode`。
- 服务器设置页在托管发行版中同时提供“使用 AgentHub 云端”和自托管地址表单。服务器选择变化后，主界面会重新加载对应的控制台并清除上一台服务器的返回历史。
- 控制台无法连接时弹出对话框，提供“重试”和“服务器设置”。
- 通知服务轮询的地址与当前生效的服务器保持一致。

## 安全边界

- 托管地址只在构建时确定，并在运行时再次校验；应用不会信任任何运行时传入的任意地址。
- 传给控制台的只有 `mode=register` 或 `mode=login` 这一公开提示。会话 Cookie、CSRF 令牌、密码和验证码都不会出现在 URL 中，也不会转交给系统浏览器。
- 桌面端和 Capacitor 端沿用原有的同源导航限制与权限白名单，托管地址只是成为“已配置的源”，没有获得额外权限。
- 桌面端控制台预加载脚本只新增 `openServerSetup()`，它只能打开设置窗口；读取和修改配置的接口仍然只对设置窗口开放，并校验调用方。
- Capacitor 桥新增只读的 `distributionMode()`，与其他桥方法一样只在当前页面属于已配置的源时返回结果。`ServerSetupActivity` 仍然不对外导出。
- 原生移动端只在设备安全存储中新增两个不含敏感信息的标记：是否登录过托管账号、是否关闭过首次工作提示。
- 没有新增任何本地文件访问能力。本地文件仍然只能在明确授权后由 Worker 或 MCP 访问。

## 集成约定

以下内容由其他模块负责，客户端按此约定工作。

### Web 控制台

- 根路径识别 `?mode=register` 与 `?mode=login`。已登录时忽略该参数；注册关闭时回退到登录。
- 可选：在登录页或设置中提供切换服务器的入口。桌面端调用 `window.agentHubDesktop.openServerSetup()`，Capacitor 端调用 `window.AgentHubAndroid.openServerSetup()`，并可用 `window.AgentHubAndroid.distributionMode()`（返回 `"hosted"` 或 `"self-hosted"`）决定是否显示。

### 后端

- `GET /api/auth/hosted` 无需登录，返回 `{enabled, registration_enabled, cloud_enabled, verification_required}`，四个字段均为布尔值。返回 404、405、410 或 501 时，原生端按未启用托管处理。
- `POST /api/auth/register/request`，请求体 `{email}`。响应中的 `resend_after_seconds` 决定原生端再次获取验证码前的等待时间，缺失时按 60 秒处理。无论邮箱是否已注册，原生端的提示都相同。
- `POST /api/auth/register`，请求体 `{email, password, code}`，成功时与登录一样设置会话和 CSRF Cookie，并返回 `{user, csrf_token, space}`。`space` 是新建的个人空间；为 `null` 时原生端会提示没有可访问的空间。
- `verification_required` 为 `false` 时，原生端不显示验证码一步，请求体也不包含 `code` 字段。
- 原生端在本地要求密码至少 12 位，与后端 `RegisterIn` 和 Web 控制台一致。调整长度时请同步修改 `apps/mobile-native/src/auth/hostedRegistration.ts` 中的 `HOSTED_PASSWORD_MIN_LENGTH`。
- 错误提示优先显示 `detail.message` 中的中文说明。没有中文说明时，按 HTTP 状态和 `detail.code` 中的关键词归类：429 或含 `RATE`、`LIMIT` 为操作频繁；含 `CODE`、`VERIF` 为验证码问题；409 或含 `EXIST`、`REGISTERED` 为邮箱已注册；含 `PASSWORD` 为密码不符合要求；403、404 或含 `DISABLED`、`CLOSED` 为暂未开放注册。其余情况显示通用提示，不展示原始诊断文本。

### 发布流程

- `.github/workflows/release.yml` 与 `android-apk.yml` 目前没有传入 `AGENTHUB_HOSTED_APP_URL`。需要托管发行版时，在执行 `desktop:package:*`、`mobile:native:build:android`、`mobile:build:release` 的作业环境中设置该变量。开源自托管发行版保持不设置。
- 托管源需要与自托管服务器一样提供 `/downloads/desktop/desktop-updates-manifest.json`、`/downloads/agenthub-native-android-release.apk`、`/downloads/agenthub-android-release.apk` 和 `/updates/`，客户端的更新检查才会生效。

## 已知限制

- 原生移动端没有内嵌 WebView，也没有原生的云端任务入口。托管用户的首个云端任务需要在系统浏览器的 Web 控制台中发出，并在浏览器里重新登录一次。要在应用内完成，需要引入 WebView 依赖或实现原生的任务入口。
- Capacitor 托管发行版在控制台正常加载时，切换到自托管服务器依赖 Web 控制台提供入口。在此之前，以自托管为主的用户应使用未嵌入托管地址的安装包或原生移动端。
- 首次启动的注册提示只出现一次。先在官网注册、再下载客户端的用户会先看到注册页，需要切换到登录。
- iOS 与 Android 使用同一份 Expo 配置，但 iOS 制品没有对应的嵌入校验脚本。
- 桌面端在同一个工作区先做托管打包、再直接运行未打包的开发版本时，会沿用 `dist/` 中上一次写入的托管地址；重新执行任一打包脚本会按当前变量写入或删除。

## 发布前核验

自动化检查：

```powershell
npm run client:core:test
npm run desktop:test
npm run desktop:build
npm run mobile:test
npm run mobile:native:test
npm run mobile:native:typecheck
```

`AgentHubHostedUrl` 另有 JVM 单元测试，在 `apps/mobile/android` 下执行 `gradlew testDebugUnitTest`。

制品检查，托管与自托管两种发行版都需要：

1. 桌面安装包：托管版的 `resources/app.asar` 中存在 `dist/hosted-distribution.json` 且内容为预期的源，自托管版中不存在该文件。
2. 原生 APK：构建日志中 `verify_android_runtime` 与 `verify_android_hosted` 均通过；`assets/app.config` 的 `extra.agenthub.hostedAppUrl` 与预期一致，或在自托管版中不存在。
3. Capacitor APK：资源 `agenthub_hosted_app_url` 为预期的源，或在自托管版中为空。

真机与安装包冒烟，每个客户端分别进行：

1. 全新安装后冷启动，确认直接到达注册入口，没有服务器设置步骤。
2. 完成注册，发出一个真实任务，重启应用后仍处于登录状态。
3. 切换到自托管服务器，再切换回托管控制台。
4. 覆盖安装到已保存自托管服务器的旧版本上，确认仍然连接原服务器。
5. 断网启动，确认出现重试入口。
6. 原生 Android 按 `AGENTS.md` 的清单检查冷启动与 `logcat`。
