# DockerVPNGate

DockerVPNGate 是一个基于 VPNGate 的多出口 HTTP/SOCKS5 代理网关。服务在单个 Docker 容器中维护 5 条独立 OpenVPN 隧道，并提供响应式 Web 管理界面。


## 功能

- 5 个固定容器代理端口，每个端口对应独立 VPN 节点和 `tun` 网卡。
- 每个端口可以单独选择优先国家/地区和出口 IP 类型。
- 每个代理可独立选择“自动切换”或“固定选中”：自动模式在失效后按“地区 + IP 类型 → 仅地区 → 允许重复连接”逐级降级选择节点，固定模式只保留并重连手动选中的节点。
- 自动模式不会跨地区回退：所有降级均无法找到节点时进入等待节点刷新状态，符合配置的节点恢复后自动切回。
- 内部支持 HTTP 与 SOCKS5 自适应代理协议。
- 代理目标域名优先通过对应 VPN 隧道使用 DoH 解析，国外解析器失败后才尝试国内解析器，全部 DoH 失败后再回退普通 DNS。
- 五个代理端口共用一组可动态修改的认证凭据。
- 节点有效性通过任务队列和默认 8 个工作线程并发检测。更新节点可取消当前队列，并在新旧节点全量测试后提交节点池。
- 节点延时在 OpenVPN 隧道建立后通过该隧道请求 Google `generate_204` 实测，不使用入口服务器 Ping 冒充出口延时。
- 节点池默认按国家或地区各保留最多 10 个节点，也可跨地区按实测延迟保留指定数量的可用节点。
- API 拉取失败或返回空结果时不会清空本地节点池；测试/更新异常时会恢复更新前快照。
- 节点列表固定从 `https://www.vpngate.net/api/iphone/` 拉取。
- “更新节点”负责拉取、合并和检测，“连接测试”只检测现有缓存，不会重复请求 VPNGate API。
- 节点地区偏好、后台凭据和运行配置持久化到项目目录 `./vpngate_data`。
- Web 面板提供可筛选、搜索和自动刷新的结构化运行日志。
- “系统概览”并排展示五个代理的状态、出口 IP、节点延迟、实时速率和今日流量。点击代理名称可展开线路详情，点击“管理”可调整配置。“实时流量”中的“清零”会重置全部代理的统计，容器重启后也会重新计量。
- “节点池”支持按地区、IP 类型和状态筛选。展开“地区分布”可查看各地区的可用数量，打开“显示全部列”可查看协议、官方 Ping、会话数和线路评分等信息。

## 前置条件

- Linux 主机或支持 TUN 的 Linux 容器环境。
- 宿主机存在 `/dev/net/tun`。
- Docker Compose v2。

Linux/macOS Shell：

```bash
test -c /dev/net/tun && echo "TUN is ready"
```

PowerShell：

```powershell
# 这项检查需要在 Linux Docker 主机上执行。
# 如果你正在 Windows 上远程管理 Linux 服务器，请在服务器 Shell 中执行上面的命令。
```

## Docker Compose 部署 

安装docker: 
```
curl -fsSL https://get.docker.com -o get-docker.sh
sh get-docker.sh
```

设置docker自启动: 
```
systemctl enable docker
```

下载 Compose 配置并进入项目目录：

```bash
git clone https://github.com/snakexgc/DockerVPNGate.git
cd DockerVPNGate
```

Linux/macOS Shell：

```bash
docker compose pull
docker compose up -d --no-build
docker compose ps
docker logs -f DockerVPNGate
```

PowerShell：

```powershell
docker compose pull
docker compose up -d --no-build
docker compose ps
docker logs -f DockerVPNGate
```

如需固定到已发布的 tag，在项目目录创建 `.env` 文件：

```dotenv
DOCKERVPNGATE_IMAGE=ghcr.io/snakexgc/dockervpngate:v1.0.0
```

将 `v1.0.0` 替换为需要部署的版本，然后重新执行 `docker compose pull` 和 `docker compose up -d --no-build`。

访问管理页面需要使用安全路径：

```text
http://服务器IP:8787/安全路径/
```

安全路径可通过下面“查看初始账号”命令中的 `URL path` 获取。DockerVPNGate 不会在根路径自动跳转到安全路径，避免泄露后台入口。

如果访问 `http://服务器IP/` 或域名根路径看到 nginx 欢迎页，这是预期效果；只有访问带安全路径的链接才会进入 DockerVPNGate 登录界面。

## 查看初始账号密码和安全地址

Linux/macOS Shell：

```bash
docker exec DockerVPNGate python -c 'import json; c=json.load(open("/var/lib/dockervpngate/ui_auth.json")); print("URL path:", c["secret_path"]); print("username:", c["username"]); print("password:", c["password"])'
```

PowerShell：

```powershell
docker exec DockerVPNGate python -c "import json; c=json.load(open('/var/lib/dockervpngate/ui_auth.json')); print('URL path:', c['secret_path']); print('username:', c['username']); print('password:', c['password'])"
```

如果当前目录已挂载 `./vpngate_data`，也可以在宿主机直接查看。

Linux/macOS Shell：

```bash
python -m json.tool ./vpngate_data/ui_auth.json
```

PowerShell：

```powershell
Get-Content .\vpngate_data\ui_auth.json | ConvertFrom-Json | Select-Object username,password,secret_path
```

## 固定内部端口

容器内部端口不允许在 Web 面板中修改：

| 功能 | 容器端口 | 隧道 |
| --- | --- | --- |
| Web 管理 | `8787` | - |
| 代理 1 | `7928` | `tun0` |
| 代理 2 | `7929` | `tun1` |
| 代理 3 | `7930` | `tun2` |
| 代理 4 | `7931` | `tun3` |
| 代理 5 | `7932` | `tun4` |

每个代理端口同时支持 HTTP 和 SOCKS5，并对应独立的 OpenVPN 隧道。默认 Compose 仅将代理端口映射到宿主机回环地址。

### DNS 优先级

代理目标域名的解析请求会绑定到该代理对应的 `tun` 网卡，不会通过宿主机物理网络泄漏。解析顺序固定为：

1. `https://dns.cloudflare.com/dns-query`（通过 `1.1.1.1` 引导连接）
2. `https://dns.google/dns-query`（通过 `8.8.8.8` 引导连接）
3. `https://dns.alidns.com/dns-query`（通过 `223.5.5.5` 引导连接）
4. 普通 DNS `1.1.1.1`
5. 普通 DNS `8.8.8.8`
6. 普通 DNS `223.5.5.5`

每一级失败或超时后才会尝试下一级，因此国外 DNS 优先、国内 DNS 兜底。DoH 使用固定引导 IP 避免解析 DoH 服务自身时产生循环，同时仍按域名校验 HTTPS 证书。所有隧道 DNS 都失败时，代理连接会直接失败，不会回退容器或宿主机的系统解析器。

同一隧道并发查询相同域名时共享一次解析。默认解析总预算为 6 秒，计入 20 秒的目标建连预算。成功结果缓存 60 秒，失败缓存 2 秒，隧道切换时清除对应接口的缓存和未完成查询。连接建立后，两个方向可以独立转发，单向拥塞时每个方向最多暂存 64 KiB。

Docker Compose 另外为管理程序、VPNGate API 和 OpenVPN 等普通容器流量配置了 `1.1.1.1`、`8.8.8.8`、`223.5.5.5`。Docker 的 `dns` 配置只接受普通 DNS 服务器 IP，不接受 DoH URL；完整的 DoH 优先链由代理程序负责。

Linux/macOS Shell：

```bash
curl -x http://127.0.0.1:7928 https://api.ipify.org
curl --proxy socks5h://127.0.0.1:7929 https://api.ipify.org
```

PowerShell：

```powershell
curl.exe -x http://127.0.0.1:7928 https://api.ipify.org
curl.exe --proxy socks5h://127.0.0.1:7929 https://api.ipify.org
```

五个端口共用一组代理用户名和密码，可在 Web 面板的“系统设置 → 共享代理认证”中修改。

每个代理端口都能独立设置节点失效策略：

- “自动切换”：当前节点失效后，优先选择地区和 IP 类型范围内实测延迟最低的可用节点；该地区没有匹配 IP 类型的节点时，降级为该地区任意 IP 类型中延迟最低的未占用节点；该地区可用节点不足时，允许重复使用已被其他端口占用的节点以保证连通；以上全部降级后仍无可用节点时进入等待节点刷新状态（不跨地区回退），节点池刷新后自动重试，符合配置的节点恢复后自动切回。仅配置 IP 类型而未配置地区时不限定地区，直接全局按“IP 类型 → 延时最低 → 节点复用 → 等待刷新”降级。
- “固定选中”：不会切换到其他节点，固定节点恢复可用后仍只重连该节点。

## 节点缓存池

在 **系统设置 → 节点缓存池** 中选择保留方式。两种模式分别保存数量，切换时会恢复上次设置。升级后仍使用原有的地区限额。

| 保留方式 | 默认值 | 设置范围 | 选取规则 |
| --- | --- | --- | --- |
| 按地区保留 | 每地区 10 个 | 1–200 | 各地区独立计算名额，适合需要覆盖多个地区的代理。 |
| 按总数保留 | 全局 200 个可用节点 | 1–2000 | 跨地区按 Google 204 实测延迟从低到高保留，延迟相同优先选择评分高的节点。某些地区可能没有节点。 |

例如，要保留 200 个可用节点，选择“按总数保留”，输入 `200` 并保存。后台会先按新规则整理已有缓存。点击“节点池 → 更新节点”可立即拉取并测试更多候选，也可以等待自动更新。“API 最大候选数”独立控制每次拉取的规模。若只有 150 个节点通过测试，就保留这 150 个，页面显示 `150 / 200`。

两种模式都会保护正在使用、连接中预留和固定选中的节点。按总数保留时，受保护的可用节点占用名额，暂不可用的受保护节点单独保留。若受保护的可用节点已超过目标，仍会全部保留。页面将缓存总数和可用数量分开显示。

按地区保留时，住宅和移动节点优先占每地区约一半名额，数量不足时由本地区其他类型的可用节点补足。有效新节点先替换超时旧节点，再替换延迟最高的旧节点。某地区新旧节点全部超时时，会优先轮换为新抓取的节点，并尽量保留该地区的配额。

- **更新节点** 会取消当前测试队列，拉取一份 API 快照，与 `./vpngate_data/nodes.json` 中的缓存去重暂存。完成全量测试后，按最新设置选取节点。API 请求失败、返回空列表或测试流程异常时，会保留原节点池。
- **连接测试** 只更新现有缓存的测试结果，不拉取候选或增删节点。可用数量会随检测结果变化。

测试期间重复点击“连接测试”会直接忽略；测试期间点击“更新节点”会清空待测队列、终止临时测试隧道，等待拉取和缓存合并完成后再重新入队。

连接测试会先建立节点的临时 OpenVPN 隧道，再通过该隧道访问 `https://www.google.com/generate_204`，页面中的实测延时为该 HTTPS 请求的完整耗时。无法通过隧道取得 HTTP 204 的节点会标记为不可用。

### 性能调优

节点检测会为每个工作线程建立一条临时 OpenVPN 隧道。五个代理独立执行健康检查和重连，单个端口同一时间只运行一个守护任务。首次全量测试完成后，后续维护期间掉线的端口可使用上一轮已验证的节点恢复。自动重连前会再次核实节点状态和占用情况。仅出口 IP 查询失败时，该节点等待 15 秒后再参与自动连接，仍可手动重试。

测速中间结果按批次追加到 `nodes.progress.jsonl`，不重复写入 OpenVPN 配置。批次结束时合并为原格式的 `nodes.json`，再删除进度文件。进程中途退出后，服务会读取与当前节点文件匹配的完整记录。升级或备份时建议保留整个数据目录，无须手动转换旧节点池。

节点池和代理节点列表每页显示 50 条，搜索、排序和筛选覆盖全部节点。节点及日志请求支持条件刷新，数据未变时复用当前页面。日志筛选首次查询可能需要扫描保留的全部日志，后续相同查询只读取新增记录。

这三个参数可以直接在 Web 管理页面的“系统设置 → 节点检测性能”中修改。

- “节点检测并发数”：默认 8，范围 1–8；下一批节点检测生效。
- “API 最大候选数”：默认 300，范围 1–2000；下一次更新节点生效。
- “每节点自动重测间隔”：默认 10 秒，范围 1–3600；下一轮自动调度时生效。

小型服务器可设置为 `2 / 150 / 30`。并发数和候选数越小，CPU 峰值越低，但全量检测更慢、节点覆盖更少；自动重测间隔越大，平均 CPU 消耗越低，但节点状态更新更慢。这三个参数由 WebUI 统一管理，并持久化到 `vpngate_data/ui_auth.json`。

## 修改外部端口

容器内部端口固定，宿主机端口通过 [docker-compose.yml](docker-compose.yml) 的 `ports` 配置修改。只修改左侧的宿主机端口，不要修改右侧容器端口。例如把宿主机 `18001` 映射到代理 1：

```yaml
ports:
  - "127.0.0.1:18001:7928/tcp"
```

如需允许其他设备连接，可将某个映射中的 `127.0.0.1:` 删除。对公网开放前必须在“系统设置”中启用代理认证，并通过防火墙或云安全组限制来源 IP。

## 不使用 Compose 部署

先拉取 GHCR 镜像，再直接创建容器：

Linux/macOS Shell：

```bash
docker pull ghcr.io/snakexgc/dockervpngate:latest

docker run -d \
  --name DockerVPNGate \
  --restart unless-stopped \
  --dns 1.1.1.1 \
  --dns 8.8.8.8 \
  --dns 223.5.5.5 \
  --cap-add NET_ADMIN \
  --cap-add NET_RAW \
  --device /dev/net/tun:/dev/net/tun \
  --sysctl net.ipv4.ip_forward=1 \
  --sysctl net.ipv4.conf.all.rp_filter=2 \
  --sysctl net.ipv4.conf.default.rp_filter=2 \
  -p 8787:8787 \
  -p 127.0.0.1:7928:7928 \
  -p 127.0.0.1:7929:7929 \
  -p 127.0.0.1:7930:7930 \
  -p 127.0.0.1:7931:7931 \
  -p 127.0.0.1:7932:7932 \
  -v dockervpngate-data:/var/lib/dockervpngate \
  ghcr.io/snakexgc/dockervpngate:latest
```

PowerShell：

```powershell
docker pull ghcr.io/snakexgc/dockervpngate:latest

docker run -d `
  --name DockerVPNGate `
  --restart unless-stopped `
  --cap-add NET_ADMIN `
  --cap-add NET_RAW `
  --device /dev/net/tun:/dev/net/tun `
  --sysctl net.ipv4.ip_forward=1 `
  --sysctl net.ipv4.conf.all.rp_filter=2 `
  --sysctl net.ipv4.conf.default.rp_filter=2 `
  -p 8787:8787 `
  -p 127.0.0.1:7928:7928 `
  -p 127.0.0.1:7929:7929 `
  -p 127.0.0.1:7930:7930 `
  -p 127.0.0.1:7931:7931 `
  -p 127.0.0.1:7932:7932 `
  -v dockervpngate-data:/var/lib/dockervpngate `
  ghcr.io/snakexgc/dockervpngate:latest
```

直接运行 Docker 时，配置、地区偏好、节点缓存和日志保存在 `dockervpngate-data` 命名卷中，重建容器不会丢失。

## 开发流程

镜像基于 `python:3.15-slim-trixie`（Debian 13）。应用仅使用 Python 标准库，前端无需 npm 构建。OpenVPN 2.7 来自 [Debian Backports](https://packages.debian.org/trixie-backports/openvpn)，其他系统工具使用 Debian 稳定版软件源。代理和临时测试隧道均禁用 OpenVPN 2.7 的默认 DNS 脚本，避免单条隧道改写容器共享的 DNS 设置。

在本地刷新基础镜像和系统依赖时，可从仓库根目录运行 `docker compose build --pull --no-cache`。这一步只构建镜像，不会替换正在运行的容器。

开发或修改源码时，从仓库根目录使用 Compose 的本地构建配置：

```bash
git clone https://github.com/snakexgc/DockerVPNGate.git
cd DockerVPNGate
docker compose up -d --build
docker compose ps
docker logs -f DockerVPNGate
```

`--build` 会使用当前目录的 [Dockerfile](Dockerfile) 重新构建镜像。修改代码后再次执行 `docker compose up -d --build` 即可更新开发容器；生产部署应继续使用前面的 `pull` 和 `--no-build` 流程。

## 安全提示

不要将无认证代理直接暴露到公网。需要远程使用时，请先在 Web 设置中配置代理用户名和密码，并通过防火墙或云安全组限制来源 IP。

## 维护参考

项目模块职责、关键状态机和维护回归清单见 [PROJECT_MEMORY.md](PROJECT_MEMORY.md)。

## License

[MIT](LICENSE)
