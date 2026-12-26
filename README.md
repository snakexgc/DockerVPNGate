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
- 节点有效性通过任务队列和默认 8 个工作线程并发检测；更新节点可取消当前队列，并在新旧节点全量测试后提交地区节点池。
- 节点延时在 OpenVPN 隧道建立后通过该隧道请求 Google `generate_204` 实测，不使用入口服务器 Ping 冒充出口延时。
- 持久化节点缓存池按国家/地区独立限额，默认每地区最多 10 个节点(可设置)；更新时先完成新旧节点全量测试，再优先替换超时节点，其次替换实测延迟最高的旧节点。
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

节点缓存池默认对每个国家/地区保留最多 10 个节点，可在 Web 面板的“系统设置 → 节点缓存池”中调整（范围 1–200）。各地区独立计算限额，所以日本、韩国等节点较多的地区不会挤占其他地区的名额。总池大小由“实际覆盖地区数 × 每地区上限”动态决定。

每个地区的节点池为住宅/移动类型保留约一半名额；当本地区可用的住宅/移动节点不足时，会用本地区其他类型（数据中心）的可用节点补足到配额，保证地区池尽量满额且节点优先可用，不会因住宅节点不足而留下空位。

更新采用两阶段流程：先把新节点与 `./vpngate_data/nodes.json` 中的旧缓存去重暂存，对全部候选节点完成 Google 204 测试，再按地区落盘。有效新节点先替换超时旧节点；仍有有效新节点时替换延迟最高的旧节点。当前正在使用或固定选中的节点不会被淘汰。

如果某地区的新旧节点全部超时，会优先轮换为本次新抓取节点，并在候选数量足够时仍保留到该地区设置的节点数。VPNGate 拉取失败、返回空列表或检测流程异常时，不会用空结果覆盖原节点池。

- “更新节点”：取消当前测试队列，拉取一份 API 快照，对本地与新节点全量检测，再按地区限额更新缓存池。
- “连接测试”：只测试当前缓存池，不拉取 API，也不改变缓存池成员。

测试期间重复点击“连接测试”会直接忽略；测试期间点击“更新节点”会清空待测队列、终止临时测试隧道，等待拉取和缓存合并完成后再重新入队。

连接测试会先建立节点的临时 OpenVPN 隧道，再通过该隧道访问 `https://www.google.com/generate_204`，页面中的实测延时为该 HTTPS 请求的完整耗时。无法通过隧道取得 HTTP 204 的节点会标记为不可用。

### 性能调优

节点检测会为每个工作线程建立一条临时 OpenVPN 隧道，是维护期间最主要的 CPU 来源。检测结果会批量写回紧凑格式的 `nodes.json`，避免对每个节点反复解析和重写整个节点池。常驻守护线程会复用节点缓存，日志页面从文件尾部读取，Web 心跳成功请求也不会重复写入访问日志。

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
