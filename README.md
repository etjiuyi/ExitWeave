# ExitWeave · 出口编织

ExitWeave 是一个 Linux VPS 项目。它读取 VPNGate 节点目录，尝试标注出口 IP 类型，并在用户选定节点后启动 OpenVPN 隧道、SOCKS5，以及可选的 VLESS、VMess、Trojan 和客户端订阅。

## 当前版本范围

- 最多 10 个出口槽位并行（面板可设置启用 1-10 个并持久化）。每槽位独立 OpenVPN 隧道（tun0-tun9，route-nopull 不接管主机默认路由）与独立 SOCKS5 端口：槽位1=20000，槽位2-10=21002-21010。sing-box 提供 VLESS（20001）、VMess（20002）、Trojan（20003）的 WebSocket + TLS 入口，同端口多用户、按槽位路由到各自隧道。订阅按协议与客户端分别提供（v2rayN/v2rayNG/Shadowrocket 的 base64、Clash/Mihomo 的 YAML、sing-box 的 JSON、Surge 配置），每条订阅含每个已连接槽位一个节点，名称为国家 + 出口 IP + 协议（不含“槽位”字样），指纹浏览器不同窗口可用不同槽位 SOCKS5。槽位断连时看门狗自动用预备出口顶替该槽位（手动断开除外）。
- SOCKS5 支持 TCP CONNECT，明确拒绝 UDP ASSOCIATE。
- IP 类型显示为 residential（家宽住宅线索）、mobile（移动宽带）、hosting（机房）或 unknown（未知）。VPNGate 通常不提供家宽标签，第三方风险数据与 ASN 只能提供线索。普通 ISP ASN 被标为中等置信度住宅线索，无法证明具体线路属于家宽。
- “只允许家宽”仅接受当前分类为 residential 的节点。分类错误可能导致节点漏选或误选。
- 面板由 Linux VPS 运行。SOCKS5 默认只绑定 VPS 回环地址，需在面板中明确开启远程访问后才绑定外部接口。来源 IP 限制是可选高级设置。

## 运行要求

- Linux VPS，Python 3.10 或更高版本
- OpenVPN 2.x
- root 权限或等效的 TUN 与路由权限
- VPS 能访问 VPNGate 和 IP 信息数据源

项目的运行目标是 Linux VPS。Windows/macOS 仅可用于开发，不支持真实隧道运行。

## Ubuntu/Debian 一键安装

推荐在 Ubuntu/Debian VPS 上使用仓库根目录的 **install.sh**。先说明结论：**脚本能完成软件安装和服务启动，但不是只跑脚本就全部完成**——域名解析、VPS 防火墙、证书申请这几步需要你按下面顺序手动做，脚本不会替你改 DNS、开防火墙或自动申请证书。

### 完整部署顺序（首次使用照此做）

1. **准备域名（可选，但要用 HTTPS/协议功能则必须）**：在域名服务商添加 A 记录，把域名（例如 `panel.example.com`）指向 VPS 公网 IPv4，等待解析生效。不要填 VPN 节点的出口 IP。VPS 有 IPv6 时可再加 AAAA 记录指向 VPS 公网 IPv6；注意如果你的代理节点 IPv6 出口有问题，面板域名可能打不开，此时可先只加 A 记录。
2. **开 VPS 防火墙/安全组**：脚本不会替你修改服务商防火墙。先允许 TCP `8787`（面板 HTTP，来源建议限制为你自己的公网 IP，IPv4 用 `你的公网IP/32`）。要用域名证书与协议功能，再允许 TCP `80`（申请证书）、`443`（面板 HTTPS 与订阅）、`20001`/`20002`/`20003`（VLESS/VMess/Trojan）。要用远程 SOCKS5，再允许对应端口（槽位1=`20000`，槽位2-10=`21002-21010`），来源同样建议限制为自己的公网 IP。
3. **在 VPS 终端运行一键脚本**（需 root/sudo；首次运行前确认 `/opt/ExitWeave` 没有不相关文件，并确保 VPS 带外控制台可用）：

        curl -fsSL https://raw.githubusercontent.com/fengyuemoo/ExitWeave/main/install.sh -o exitweave-install.sh && sudo bash exitweave-install.sh

   脚本会：安装依赖（git/python3/OpenVPN/iproute2/certbot，以及 sing-box 官方源）、克隆或快进更新 `/opt/ExitWeave`、运行只读预检、生成管理令牌写入 `/etc/exitweave/exitweave.env`（仅 root 可读）、启用并启动 systemd 服务、安装 `exitweave-info` 命令和 certbot 续期后重启服务的 hook，最后打印管理令牌和面板地址。脚本**不会**自动连接 VPN 节点，也**不会**自动申请证书。
4. **安装时填写面板域名**：交互终端会询问“面板域名（可留空）”。填第 1 步的域名，结束时会显示 `http://域名:8787/`；留空则显示 VPS 公网 IPv4 地址。注意：这里填的域名**只用于显示面板地址**，脚本不校验 DNS 是否解析到本机，也不把它传给证书/协议设置——第 6 步还要在面板里把同一域名再填一遍。
5. **打开面板**：浏览器打开脚本输出的地址（此时是 HTTP 8787），输入管理令牌。面板深浅色首次进入会跟随你本机系统的深浅色设置，手动切换后记住你的选择。
6. **在面板填域名并申请证书启用 HTTPS**：打开“设置 → 远程代理”，填写同一域名，点“保存域名”，再点“申请 HTTPS 证书”。后端用 certbot 的 HTTP-01 方式申请（`certbot certonly --standalone`），要求域名已解析到本 VPS 且公网 TCP 80 可达。成功后，`https://域名/`（443）即提供面板 HTTPS 与订阅；公网 HTTP 8787 随即只跳转到 HTTPS、不再提供面板（避免管理令牌明文传输），已打开的 HTTP 标签页会自动跳到 HTTPS 并需重新输入令牌。8787 仅回环地址仍可经 SSH 隧道作应急入口；若你的网络无法访问该 HTTPS 域名，可在服务环境设 `EXITWEAVE_ALLOW_HTTP_PANEL=1` 恢复公网 HTTP 面板（令牌将明文传输，不推荐）。证书续期由 certbot 自动进行（安装脚本会启用 certbot.timer），续期后 hook 会重启服务加载新证书；面板“设置 → 远程代理”会显示证书到期日期和剩余天数，剩余不足 21 天或已过期时会明确警告，已过期证书不再视为就绪。
7. **连接节点并使用**：在面板选择/连接节点；要用 SOCKS5，在“设置 → 远程代理”打开远程访问并保存（保存后当前隧道会断开，需重新连接），再把对应槽位 SOCKS5 地址填入指纹浏览器等客户端；要用 VLESS/VMess/Trojan，点右上角“订阅链接”复制对应客户端/协议的订阅导入。

SOCKS5 默认只绑定 VPS 回环地址，开启远程访问后才绑定外部接口；来源 IP 限制是可选高级设置。SOCKS5 用户名和密码在面板生成并显示，且会持久化保存（断开、重启、切换节点后不变），SOCKS5 本身不加密认证信息和代理数据，请仅在可信网络使用，不要把完整连接地址发给他人。

### 忘记面板地址或管理令牌时找回

登录 VPS，在终端运行：

    sudo exitweave-info

这个命令由一键安装脚本安装到 `/usr/local/bin/exitweave-info`，会读取 `/etc/exitweave/exitweave.env` 并显示面板地址和管理令牌；如果当前有活动出口，还会显示当前 SOCKS5 地址、用户名和密码。安装时填了面板域名时显示 `http://域名:8787/`，没填时显示 VPS 公网 IP 的面板地址。如果已经按上文第 6 步申请证书启用了 HTTPS，日常请用 `https://域名/` 访问面板（公网 HTTP 8787 只会跳转到 HTTPS）。

如果提示找不到 `exitweave-info` 命令（例如很旧的安装），可直接查看配置文件找回令牌和域名：

    sudo grep -E '^(EXITWEAVE_ADMIN_TOKEN|EXITWEAVE_PANEL_DOMAIN|EXITWEAVE_UI_PORT)=' /etc/exitweave/exitweave.env

管理令牌相当于面板密码，不要把输出发给他人或上传到仓库。

## 域名、证书与协议说明

域名与 HTTPS 的完整步骤见上文“完整部署顺序”第 1、2、4、6 步，这里只补充要点：

- 安装脚本询问的面板域名与面板“设置 → 远程代理”里的协议域名是**两处独立存储**，需要填两次（同一个域名）：前者只决定安装结束时显示的面板地址，后者才用于申请证书和生成协议/订阅链接。
- 证书**不会**在安装时自动申请，必须在面板点“申请 HTTPS 证书”；申请前域名须已解析到 VPS、TCP 80 可达。申请成功后 443 同时提供面板 HTTPS 和订阅；在此之前面板只有 HTTP 8787，管理令牌和面板流量在公网传输时可能被观察或篡改，请只在可信网络访问并限制安全组来源。证书就绪后请走 `https://域名/`，公网 HTTP 8787 只跳转到 HTTPS（回环 SSH 隧道应急入口保留，可用 `EXITWEAVE_ALLOW_HTTP_PANEL=1` 恢复公网 HTTP，不推荐）。
- 订阅链接相当于密码，不要公开分享。协议入口和订阅使用 TLS；SOCKS5 仍然没有加密。
- 协议与 SOCKS5 凭据会持久化保存：切换节点、断开、服务重启后再次连接，VLESS/VMess/Trojan 凭据、订阅令牌和 SOCKS5 用户名密码都保持不变，客户端无需重新导入；切换会中断现有连接，客户端需重连。没有可用出口期间协议服务停止、订阅暂不可用，但凭据不会丢失。
- 管理令牌保存在 VPS 的 `/etc/exitweave/exitweave.env`，权限仅 root 可读；安装脚本会在终端显示令牌，请妥善保存，不要分享或上传到仓库。

## 在面板中检查更新

登录面板后，点击右上角“工具”，选择“版本更新”，再点击“检查更新”。ExitWeave 会读取 GitHub main 分支的最新提交，并显示当前提交、最新提交和提交说明。检查更新不会修改 VPS。

连接日志也位于右上角“工具”菜单中。打开后可以查看 ExitWeave 事件、隧道状态和最近的 OpenVPN 输出。日志保存在内存中，服务重启后会清空。

如果发现新提交，可以点击“立即更新”。服务会在 VPS 上启动独立的更新任务，执行安全的 Git 快进更新并重启 ExitWeave。更新期间面板会短暂无法访问，成功后页面会自动重新加载。活动中的 VPN 隧道和 SOCKS5 出口会在服务重启时断开。更新要求 /opt/ExitWeave 仍是安装脚本创建的 Git 仓库，并且没有本地未提交修改。

更新任务会在拉取、安装和重启阶段保存状态。服务重新启动后，面板会继续显示成功或失败结果。当前在线更新只处理 Python、网页和其他仓库代码，并要求目标版本没有修改 deploy/exitweave.service。如果更新失败，面板会显示原因，代码不会在快进前修改。更新重启后会做健康检查（服务持续运行且面板在回环地址有响应）；健康检查未通过会自动回滚到上一版本并重启恢复，面板会显示已回滚。若回滚后仍未恢复，才需要通过 VPS 控制台查看日志。如果未来版本增加系统软件依赖或修改 systemd 服务配置，仍应在 VPS 中重新运行仓库提供的安装命令。

新功能首次加入仓库后，需要先在 VPS 中重新运行一次安装命令，让现有部署获得在线更新功能。之后符合上述条件的代码更新可以直接从面板执行。

## 手动预检参考

如果要在安装前单独查看 VPS 环境，可以在已克隆的项目目录运行：

    sudo python3 scripts/vps_preflight.py

该脚本只读取系统信息，不启动 VPN，也不修改路由。它检查发行版版本（Ubuntu 22.04+ / Debian 12+）、Python 3.10+、systemd、TUN 是否可打开、架构、磁盘空间和面板/协议端口占用；不满足的 VPS 会在安装前就明确报错，而不是装到一半才失败。

重跑安装脚本是安全的升级方式：已有管理令牌、面板域名和监听地址都会保留（回车不会清域名，回环监听不会被改成公网），服务正在运行时会先提示重启将断开当前隧道并要求确认，systemd 配置变化时旧配置会备份后替换。安装结束前会做面板健康检查，未通过会明确报错。

## 备份与卸载

- 备份：`sudo exitweave-backup` 把数据、设置、systemd 配置和证书打包到 `/root/exitweave-backup-<时间>.tar.gz`（权限 600，含令牌与私钥，勿公开分享）；恢复：`sudo exitweave-backup restore <备份文件>`。
- 卸载：`sudo exitweave-uninstall` 停止并删除服务与命令，保留数据、设置和证书，重装可恢复；`sudo exitweave-uninstall --purge` 连程序、数据和设置一并删除（证书保留，可用 `certbot delete` 删除）。

## 配置环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| EXITWEAVE_UI_HOST | 127.0.0.1 | 面板监听地址。安装脚本配置为 `::`（双栈），以便从浏览器直连 VPS |
| EXITWEAVE_PANEL_DOMAIN | 空 | 安装时填写的面板域名，仅用于显示面板地址；证书/协议域名在面板设置中另行填写 |
| EXITWEAVE_UI_PORT | 8787 | 面板端口 |
| EXITWEAVE_ALLOW_HTTP_PANEL | 0 | HTTPS 就绪后是否仍允许公网 HTTP 面板（默认只跳转 HTTPS；设 1 恢复，令牌明文，不推荐） |
| EXITWEAVE_ADMIN_TOKEN | 自动生成 | 固定管理令牌 |
| EXITWEAVE_PROXY_BASE_PORT | 20000 | SOCKS5 监听端口 |
| EXITWEAVE_PROXY_PORT_MAX | 60000 | SOCKS5 端口上限 |
| EXITWEAVE_VLESS_PORT | 20001 | VLESS 监听端口 |
| EXITWEAVE_VMESS_PORT | 20002 | VMess 监听端口 |
| EXITWEAVE_TROJAN_PORT | 20003 | Trojan 监听端口 |
| EXITWEAVE_SUBSCRIPTION_PORT | 443 | HTTPS 订阅端口 |
| EXITWEAVE_FETCH_INTERVAL | 600 | 节点自动刷新间隔，单位秒 |
| EXITWEAVE_RESIDENTIAL_ONLY | 0 | 设置为 1 时默认只显示家宽分类节点 |
| VPNGATE_API_HTTPS_URL | VPNGate iPhone API | 节点 API 地址 |
| VPNGATE_MIRROR_HTTPS_URL | 空 | 可选 HTTPS 镜像地址 |
| VPNGATE_DATA_DIR | vpngate_data | 可选 CSV 快照目录 |
| EXITWEAVE_OPENVPN_BIN | openvpn | OpenVPN 可执行文件 |

## 隐私说明

ExitWeave 本身不收集、不上传你的使用数据，管理令牌和协议凭据只保存在你的 VPS 上。但为了判断节点 IP 类型和地点，程序会把**节点出口 IP**（不是你的 IP）发送给第三方查询服务：ipquery.io、ipapi.is（IP 类型与风险）和 ip-api.com（中文地点，免费接口为明文 HTTP）；ASN 类别从 GitHub 的 ipverse/as-ip-blocks 数据集查询。节点列表来自公开节点源。连接节点后，你的代理流量经该节点出口，节点运营者能看到连接的目标地址（与使用任何公开 VPN 节点相同），请勿经它传输未加密的敏感内容。DNS 查询经出口隧道发往公共解析器（默认 1.1.1.1 / 8.8.8.8，可用 `EXITWEAVE_DNS_SERVERS` 修改），不走 VPS 本地网络。

## 重要网络安全提示

隧道使用 route-nopull，不接管 VPS 主机默认路由；代理流量按槽位绑定 tun 设备出站。每次点击连接前，ExitWeave 会重新读取当前 IPv4 出口网卡、地址、网段和网关，并建立源地址策略路由，让使用该 IPv4 地址的 VPS 管理流量继续走原网络。路由验证失败时会取消 VPN 连接。它适用于常见的单 IPv4 出口 Ubuntu/Debian VPS，可以适应网卡名、私网地址、网段或网关变化，不要求手工把这些值写入项目配置。

这项管理路由保护不能保证 VPN 节点自身可用，也不等于完整的网络隔离或 kill switch。VPS 上其他服务如果通过不同源地址发起流量，仍可能跟随 VPN 路由。当前保护只处理 IPv4 单出口场景，不接管 IPv6、多出口策略路由或用户自定义策略。连接前应断开其他 VPN，并保留 VPS 控制台等带外恢复入口。路由表 18787 和规则优先级 100 由该功能保留，如果系统已有冲突规则，连接会停止并显示错误。

如果之前按旧版排障步骤创建了 /etc/systemd/system/exitweave.service.d/management-route.conf，它包含写死的网卡和 IP。升级代码后需先检查这个文件，确认只包含旧版 ExitWeave 路由命令，再将它移走或删除，然后运行 sudo systemctl daemon-reload && sudo systemctl restart exitweave。新版本会在每次连接时按 VPS 当前网络自动重建路由，在线代码更新本身不会改写 systemd drop-in。

安装脚本会让管理面板监听公网接口（双栈 `::`），访问控制依赖管理令牌和 VPS 防火墙。证书申请成功前只有 HTTP 8787、没有 TLS 加密，安全组应尽量只允许你的公网 IP 访问；申请成功后请改用 443 的 HTTPS 面板。SOCKS5 默认仍只监听 VPS 本机回环地址。开启远程访问后，它会绑定 IPv4 外部接口，并要求正确的 SOCKS5 用户名和密码。来源 IP 限制默认关闭，可在面板高级设置中开启。开启后只接受配置中允许的来源网段。不要将来源配置为 `0.0.0.0/0`。这项应用层限制不能替代服务商防火墙规则。生成的 SOCKS5 用户名和密码只会在点击“显示凭据”后通过已认证 API 获取。

## 目录

    exitweave/config.py       环境变量与路径
    exitweave/nodes.py        VPNGate CSV、IP 类型线索、缓存
    exitweave/tunnel.py       每槽位 OpenVPN 隧道生命周期
    exitweave/socks.py        认证 SOCKS5 TCP CONNECT
    exitweave/manager.py      状态与出口协调
    exitweave/web.py          标准库 HTTP API
    exitweave/main.py         启动入口与信号清理
    exitweave/web/            中文管理界面
    tests/                    标准库单元与协议测试
    deploy/                    systemd 单元模板
    exitweave/management_route.py 连接前自动保护 VPS 管理流量路由
    scripts/                   VPS 只读预检工具

## 本地测试

    python3 -m unittest discover -s tests -v
    python3 -m compileall -q exitweave tests

## 安装时设置面板地址和终端找回信息

一键安装过程中会询问面板域名。填写已经解析到 VPS 的域名后，安装结束会显示该域名的面板地址（`http://域名:8787/`）；没有域名时直接按回车，显示 VPS 公网 IPv4 的面板地址。这个域名只用于显示地址，启用 HTTPS 还需进面板在“设置 → 远程代理”再填同一域名、保存并点“申请 HTTPS 证书”（见上文部署顺序第 6 步）；申请成功后用 `https://域名/` 访问面板。

忘记面板地址或管理令牌时，在 VPS 终端运行 `sudo exitweave-info` 即可找回，详见上文“忘记面板地址或管理令牌时找回”。SOCKS5 凭据持久化保存，断开或重启后不变。

SOCKS5 和 sing-box 的代理出站会按槽位绑定到 tun0-tun9，并限制 SOCKS5 目标为 IPv4，以避免代理流量绕过 VPN 或从 VPS 原生 IPv6 出口泄漏。

OpenVPN 自动重连可能关闭并重建同名 tun0。ExitWeave 会将重连期间的隧道标记为连接中，保留活动协议凭据，并在新一轮握手完成后由后台恢复 sing-box，不需要保持面板打开。恢复会中断已有协议连接，客户端需重连。协议启动失败会在事件日志中提示，并间隔至少 5 秒重试。普通 TLS 密钥更新不会触发该恢复流程。



> AAAA 提示：面板双栈监听（`::`）；若你的代理节点 IPv6 出口有问题导致面板域名打不开，可先删除 AAAA 记录只保留 A 记录，或为面板域名添加直连规则。
