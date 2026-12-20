# Public Website Deployment

This page covers the public root-domain website for the open-source AgentHub repo. It is separate from your self-hosted control plane.

## 两种入口

主域名承载产品、下载、安装、版本、媒体和文档链接。www 重定向到主域名，docs 重定向到仓库文档。托管控制台使用独立应用域名，先按 [托管部署](HOSTED_DEPLOYMENT.md) 验证应用。没有设置可信 HTTPS 源时仅提供下载、自托管和工作台说明。

## 渲染和发布

在 Linux 上执行，使用受版本控制的完整官网源文件和对应的部署脚本。将下列组织名、仓库和域名替换为实际值。

```bash
workdir="$(mktemp -d)"
bash scripts/deploy-website.sh --domain myagenthub.dev --github-repo holdonyb/AgentHub-OSS \
  --hosted-app-url https://app.myagenthub.dev --site-root "$workdir/site" \
  --nginx-available-dir "$workdir/available" --nginx-enabled-dir "$workdir/enabled" --render-only
node scripts/test-hosted-website.mjs --strict-deploy
```

检查 current/site-release.json 中的来源版本、托管源、路径、语言与文件哈希。真实部署前检查安装包和校验文件，缺失时不要把下载入口指向空目录。准备好 Nginx 和证书。证书目录默认位于 /etc/letsencrypt/live/DOMAIN，证书续期使用 /var/www/agenthub-certbot。HTTP 跳转放在 location / 内，保留 ACME 挑战路径。

```bash
sudo bash scripts/deploy-website.sh --domain myagenthub.dev --github-repo holdonyb/AgentHub-OSS \
  --hosted-app-url https://app.myagenthub.dev --app-vhost none --require-downloads
curl -fsS https://myagenthub.dev/site-release.json
curl -fsS https://app.myagenthub.dev/api/auth/hosted
```

托管服务单独拥有 app 子域名时，保留其独立的 HTTPS 配置，使用 --app-vhost none。跨主机转发应覆盖转发头、支持长连接并且限定来源。首发前备份旧 Nginx 虚拟主机和原站点。运行 nginx -t 后再热重载。分别检查中英文页面、窄屏菜单和注册登录链接，目标为 /?mode=register 和 /?mode=login。还应核验下载文件哈希、缺失资源返回 404、主域名和 www 的证书。

## 回滚

`--keep-releases` 默认保留 5 个版本，包含当前版本和回滚版本。这两个链接的目标始终受保护，即使设为 1 也会保留两者。其余名额按版本目录名从新到旧分配。切换顺序和服务器时钟变化不会增加额外保留名额。

```bash
sudo bash scripts/deploy-website.sh --rollback --site-root /var/www/agenthub-site
```

该命令切回上一次版本链接。首次从平铺目录迁移或更换了 app 入口时，另行恢复备份的 Nginx 配置，检查域名只有一个生效的虚拟主机后再重载。安装包放在 releases 之外，单独保留原始版本、清单和校验和。
