# Sub2API 鹈鹕绘图巡检

在 Sub2API 管理员菜单里查看同一道绘图题在不同账号、不同时间的表现。每个分组单独配置，每天北京时间 **08:00、13:00** 各运行一轮，也可以在网页点「一键测试」。

> 创建一个HTML，内容是SVG绘制一只鹈鹕骑自行车的2D动画

每个账号使用配置的模型和 `xhigh` 思考强度，输出要求指定内联 SVG，以 SVG 原生动画或 CSS 自动播放。桌面最多每行三张作品卡片，可按账号名称查看，或在目录里选择历史轮次比较。「已返回 SVG」只表示回包里有完整的 SVG 标签。鸟、车架、腿的位置关系及动画质量由看图的人判断。

## 适用环境

- Linux、systemd、Python 3.10 或以上、系统时区数据库，以及与 Sub2API 同域的 HTTPS 反向代理。下面的例子使用 Nginx，假定它和查看服务运行在同一主机。
- Sub2API 使用 PostgreSQL，数据库容器内有 `psql`。采集进程通过本机 Docker 读取 `account_groups`、`groups`、`accounts`、`proxies`。所需字段见 [worker.py](worker.py) 的两条查询。采用其他表结构或密文存储的版本需要适配读取层。
- 目标是该实例管理的 OpenAI OAuth 账号，数据库中有可用的访问令牌，账号支持所选模型及 `xhigh`。发请求前重新核对分组和绑定代理。支持 HTTP、HTTPS、SOCKS5 代理，SOCKS5 由代理解析域名。无有效绑定即跳过，两个账号可以绑定同一代理。
- 宿主需要支持管理员自定义 Markdown 页面、二级标题目录、同源 iframe，以及基于 `auth_token` 和 `/api/v1/auth/me` 的会话校验。此组件可单独运行，有独立的服务、数据目录和权限。

## 部署一个分组

以下命令从本目录执行。示例实例名为 `example`。部署多个分组时，为每个分组分配独立的实例名、分组 ID、查看端口和服务用户。不同实例可以共用一份已安装的程序。

### 1. 安装程序并填写本机配置

```sh
sudo install -d -m 0755 /opt/pelican-inspector /etc/pelican-inspector
sudo install -m 0644 *.py requirements.txt /opt/pelican-inspector/
sudo python3 -m venv /opt/pelican-inspector/.venv
sudo /opt/pelican-inspector/.venv/bin/pip install -r /opt/pelican-inspector/requirements.txt

sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin pelican-example
sudo install -d -m 0755 /var/lib/pelican-inspector
sudo install -d -o root -g pelican-example -m 2750 /var/lib/pelican-inspector/example
sudo install -o root -g root -m 0600 deploy/example.env.example /etc/pelican-inspector/example.env
sudoedit /etc/pelican-inspector/example.env
```

| 配置 | 填写内容 |
| --- | --- |
| `PELICAN_SLUG` | 与文件名、服务用户后缀和菜单 slug 相同，如 `example` |
| `PELICAN_GROUP_ID`、`PELICAN_GROUP_LABEL` | 自己实例中的目标分组 ID 和界面显示名 |
| `PELICAN_MODEL` | 目标账号实际支持的模型标识 |
| `PELICAN_ORIGIN` | 浏览器访问宿主的 HTTPS 来源，含必要的端口，末尾无斜杠 |
| `PELICAN_AUTH_URL` | 宿主的 `/api/v1/auth/me` 完整地址，使用上述 HTTPS 来源或本机回环地址 |
| `PELICAN_BIND_PORT` | 本机空闲端口，与下节生成配置的端口一致 |
| `PELICAN_PG_CONTAINER`、`PELICAN_PG_DATABASE`、`PELICAN_PG_USER` | PostgreSQL 容器名、数据库名和只读角色；该角色应能在容器内通过本地 socket 非交互登录 |

数据库角色只需读取查询涉及的表和字段。查看服务以独立的普通用户运行，通过 systemd 管理的 Unix 套接字触发采集。只有采集进程需要访问 Docker。模型令牌和代理凭据取自绑定账号，配置文件里无需填写这些值。

### 2. 生成 systemd 和 Nginx 配置

```sh
python3 deploy/render_units.py example 8787 generated/example
sudo install -m 0644 generated/example/*.service generated/example/*.socket generated/example/*.timer /etc/systemd/system/
sudo install -d -m 0755 /etc/nginx/snippets
sudo install -m 0644 generated/example/pelican-example.nginx.conf /etc/nginx/snippets/
```

在提供 Sub2API 的 HTTPS `server` 块内添加以下一行。它将 Markdown 页面和巡检 API 原样转发到该实例，鉴权接口继续由宿主提供。

```nginx
include /etc/nginx/snippets/pelican-example.nginx.conf;
```

```sh
sudo nginx -t && sudo systemctl reload nginx
sudo systemctl daemon-reload
sudo systemctl enable --now pelican-example-view.service pelican-example-manual.socket
```

### 3. 接入菜单并核验

在 Sub2API 后台添加仅管理员可见的**内置 Markdown 页面**，菜单 ID 和页面 slug 均填写 `example`。对应 `custom_menu_items` 的字段为 `id=example`、`page_slug=example`、`url=md:example` 和 `visibility=admin`。宿主页面路径为 `/custom/example`，Markdown 接口为 `/api/v1/pages/example`。组件把每轮巡检写成二级标题，宿主据此生成侧栏目录。

1. 从未登录会话请求下列接口，应得到 HTTP 401。普通用户凭有效会话访问报告时应得到 HTTP 403。
   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/_pelican/example/history
   ```
2. 用管理员账号从宿主菜单进入，点「一键测试」。这会对符合条件的账号发起真实模型请求并使用其额度。新轮次出现在目录中，卡片显示账号名称、绑定代理编号和结果。
3. 启用两个定时器并查看下次触发时间。日历以北京时间定义，`list-timers` 按系统本地时区显示。启用持久定时器可能触发补跑，同一实例同一天的同一时段会去重。
   ```sh
   sudo systemctl enable --now pelican-example-0800.timer pelican-example-1300.timer
   systemctl list-timers 'pelican-example-*.timer'
   ```

上游响应未完成、超时、网络故障、HTTP 408/429 或 5xx 等临时错误会自动重试，首次请求失败后最多再尝试五次。每次重读该账号的当前代理绑定。最近七天内，参数与当前配置一致的失败轮次可在账号卡片上点「重试此账号」，结果更新在原轮次中。

报告保存在 `/var/lib/pelican-inspector/<slug>/`，包括账号显示名和作品。最近七个自然日使用活动报告，更早的轮次在后续采集时归档，仍可从目录查看。备份时保留整个实例目录和访问权限。页面把模型作品置于禁用脚本的沙箱中，保留可显示的内联 SVG 和动画。

## 离线验证

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

测试使用虚构账号、本机测试 HTTP 服务及 Unix 套接字。用例覆盖管理员权限、手动测试来源校验、代理绑定、每天两个时段的去重和历史回看。

## 来源和许可

原部署基线为 [daQzi/code1024-drool-router 的 97ac1d4a](https://github.com/daQzi/code1024-drool-router/commit/97ac1d4a204bc2b4ebad46cd98587f974373ba4f)。原项目基于 [NoonWake.AI 的 AI Drool Router](https://github.com/noonwake-ai/ai-drool-router)。本目录于 2026-12-01 将按账号绘图、独立分组定时器、手动运行和管理员历史画廊整理为可单独部署的扩展，沿用 LGPL-3.0-or-later。许可证正文见仓库根目录的 [LICENSE](../../LICENSE) 与 [COPYING](../../COPYING)。
