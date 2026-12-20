# imun 公开音乐目录与个人收藏

服务仅返回公开目录元数据。无需填写汽水或网易云的账号、Cookie 或签名配置。音频仍由 App 中配置的独立音乐源解析。全站搜索和个性化推荐受各平台权限约束。

## 启动

使用 Python 3.12 和 Docker。在仓库根目录运行以下命令。`server.env` 和 `data` 都放在仓库外，备份时需要同时保护数据库和密钥。已部署的实例应沿用原来的文件和密钥。

```sh
install -d -m 700 /opt/imun
install -d -m 700 -o 10001 -g 10001 /opt/imun/data
umask 077
test -s /opt/imun/server.env || python3 -c 'import secrets; print("JWT_SECRET="+secrets.token_hex(48))' >/opt/imun/server.env
install -d -m 750 -o 0 -g 10001 /opt/imun/partners
docker build -t imun-catalog:admin server
gateway=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
docker run -d --name imun-catalog --restart unless-stopped --init \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=512m \
  --group-add 10001 --cap-drop ALL --security-opt no-new-privileges \
  --memory 2g --pids-limit 512 --log-opt max-size=10m --log-opt max-file=3 \
  --env-file /opt/imun/server.env -v /opt/imun/data:/data -v /opt/imun/partners:/partners:ro \
  -p 127.0.0.1:18123:18123 imun-catalog:admin uvicorn app.main:app --host 0.0.0.0 \
  --port 18123 --no-access-log --proxy-headers --forwarded-allow-ips "$gateway,127.0.0.1"
curl -fsS http://127.0.0.1:18123/healthz
```

容器内端口须与 Dockerfile 的 HEALTHCHECK 一致（18123），改成其他端口会让健康检查永远失败。`--read-only` 必须配 `--tmpfs /tmp`：HOME 与 Chromium 配置目录都在 /tmp 下，只读根文件系统又不给 tmpfs 时平台扫码登录的浏览器起不来。`--init` 回收 Chromium 的孤儿进程；LX 音源 worker（最多 32 个 Node 进程）与 Chromium 都吃内存和进程数，512m/128 pids 的旧示例会在音源较多时 OOM 或起不来 worker。

使用 HTTPS 反向代理。路径 `/imun/` 对应 `proxy_pass http://127.0.0.1:18123/`，保留结尾斜杠。关闭此路径的访问日志，禁用共享 HTTP 缓存，请求体上限与服务端一致：通用接口 64 KiB、头像 1 MiB、歌单排序约 4 MiB（随歌单歌曲上限缩放），不要在反代层用更小的统一上限截断头像/排序；给登录注册和通用请求分别限流。禁止转发平台 Cookie。先检查 Nginx 配置再平滑加载。iOS 的 `IMUN_SERVER_URL` 在 `Sources/iOS&iPadOS/Config/Info.plist` 配置，包含 `/imun` 前缀。

SQLite 默认使用 `/data/imun.db`。也可配置 `DATABASE_URL` 使用 `postgresql+psycopg`。`JWT_SECRET` 至少为 32 个随机字符。`ACCESS_TOKEN_MINUTES` 默认 20160，`REGISTER_ENABLED` 默认为 true。注册使用邮箱及 10 到 256 位密码。尚未提供邮件验证和找回密码。退出时 App 清除本机登录状态并调 `POST /v1/auth/logout` 撤销该设备整条刷新链；令牌 14 天滑动刷新、90 天绝对上限后须重新登录，改密/禁用使旧令牌失效。使用 SQLite 在线备份接口保存数据库副本，避免复制正在写入的数据库文件。

## 接口

以下路径相对于上面的服务地址。`/v1/me/` 需要 imun 的 Bearer 令牌，其余均可匿名访问。

| 请求 | 功能 |
| --- | --- |
| `GET /healthz` | 进程健康检查 |
| `POST /v1/auth/register`、`POST /v1/auth/login` | 提交 `email` 和 `password`，成功返回令牌和用户编号 |
| `GET /v1/catalog/playlists?provider=netease` | 公开歌单，来源可换为 `qishui` |
| `GET /v1/catalog/playlists/{provider}/{remote_id}` | 公开详情和当前可读的歌曲，可因服务地区而不同 |
| `GET /v1/catalog/radios`、`GET /v1/catalog/radios/{remote_id}` | 公开电台及当批曲目 |
| `GET /v1/catalog/modes`、`GET /v1/catalog/modes/{id}` | 汽水公共场景及当批曲目，无账号个性化 |
| `GET /v1/catalog/search/songs?q=...&offset=0&limit=24` | 网易云公开搜索与汽水公开歌单内搜索，按来源分别分页 |
| `GET /v1/me/favorites` | 当前用户的全部收藏 |
| `POST /v1/me/favorites` | 提交 `provider`、`kind`、`remote_id`、`title`，可选 `subtitle`、`cover_url` 和字符串字典 `metadata` |
| `DELETE /v1/me/favorites/{id}` | 使用收藏记录编号取消收藏，成功返回 204 |
| `POST /v1/auth/refresh`、`POST /v1/auth/logout` | 滑动续期（90 天绝对上限）/ 撤销本设备刷新链 |
| `POST /v1/me/password` | 改密，其他设备令牌失效，本机返回新令牌 |
| `GET/PATCH /v1/me/profile`、`GET/PUT/DELETE /v1/me/avatar` | 显示名与头像（JPG/PNG，512 KiB 内） |
| `GET/POST /v1/me/playlists`、`POST /v1/me/playlists/with-song` | 个人歌单列表/创建（支持 Idempotency-Key） |
| `PATCH/DELETE /v1/me/playlists/{id}` | 重命名/删除歌单 |
| `GET/POST/DELETE /v1/me/playlists/{id}/songs`、`PUT .../songs/order` | 歌单歌曲增删与排序 |
| `POST /v1/me/resolve`、`POST /v1/me/prefetch` | 服务端音源竞速解析/预取，命中歌曲文件缓存返回签名流地址 |
| `GET /v1/me/audio-sources` | 已启用音源元数据（不含脚本） |

汽水搜索覆盖服务最近读取的公开歌单曲目，首次查询会载入部分推荐歌单。汽水适配器的内存缓存最多 12000 首，最长 6 小时。两个公开平台的搜索结果及成功读取的歌单会写入持久曲库，在「平台管理 → 本地曲库」按平台、类型、关键词检索。推荐列表按需在 24 小时后刷新，歌单详情在 7 天后刷新，超时或上游 5xx 时可回读旧记录。搜索本地结果不足一页时请求上游补充。清空响应缓存不删除曲库。个人歌单、合作目录和音频不进入公共曲库。`X-Imun-More` 表示还有下一页，`X-Imun-Unavailable` 标识本次不可用的来源。收藏与歌单歌曲按用户、平台、类型、规范化编号去重（网易云/汽水/波点的纯数字编号忽略前导零）。登录用户可收藏歌曲、歌单、电台、专辑、歌手。歌单和电台收藏保存引用，重开时重新加载曲目。

## 验证

```sh
cd server
python3 -m unittest discover -s tests -v
```

测试在独立进程使用临时数据库。平台测试使用模拟公开数据。发布前另行从目标服务器检查两个目录及账户同步，避免把上游地区差异误判为曲目丢失。

## 管理中心

使用 `https://api.anyther.top/imun/admin/`。普通 App 用户不能登录后台。首次使用需要服务器管理员生成一次性激活码并在页面设置独立密码，10 到 128 位。服务器只保留激活码的摘要，7 天内可用一次。管理员会话最长 8 小时，退出登录会撤销当前会话。更改管理员密码会使其他设备退出。

新部署或激活码过期且尚未激活时，在受控的服务器终端一次性执行以下命令。激活成功后删除临时文件。若已经设置了管理员密码，工具拒绝覆盖。

```sh
umask 077
codefile=$(mktemp /opt/imun/first-use.XXXXXX)
python3 -c 'import secrets,hashlib,sys; code=secrets.token_urlsafe(24); open(sys.argv[1],"w").write(code); print(hashlib.sha256(code.encode()).hexdigest())' "$codefile" | docker exec -i imun-catalog python -m app.activate
```

音源管理在「音源」页：可粘贴 LX 脚本（最大 5 MB）、编辑、启停、删除、静态测试（导入探活在管理员浏览器沙箱执行；播放解析时服务器在隔离的 Node worker 里执行已启用音源，脚本的网络请求经服务器 SSRF 防护转发），或在「从仓库导入」填任意 GitHub 公开仓库地址（如预填的 `https://github.com/pdone/lx-music-source`）列出仓库内音源逐个导入，也可「一键探活」全部未导入音源（并发 2 错峰启动、可立即停止并中断在途请求，结果日志写在每行下方、不自动入库，再选择性导入，探活通过的行复用探活令牌直接入库）（列表经 GitHub API 读取默认分支并按仓库缓存 10 分钟；也可折叠展开后用任意仓库的 .js Raw 地址导入，不跟随重定向）。粘贴、Raw 与仓库导入都先探活再入库：服务器抓取脚本后以一次性令牌暂存，脚本在管理员浏览器 Web Worker 沙箱里运行（轮试几首常见歌搜歌、调 musicUrl，播放型源用预置测试曲目），其 lx.request 经服务器 SSRF 防护代理转发、播放地址经服务器 Range 严格验活（2xx、iOS 可播格式、非试听/占位）；单源探活有 60 秒总预算（超时判未检测、队列继续）；只有在手机上也会失败的证据（地址 410/404、试听占位、.ogg、脚本明确报错）才判检测失败，探活服务器出口连不上后端（上游 4xx/5xx、超时、搜不到歌、初始化超时）判未检测并写明原因。探活通过才入库，失败/未检测不入库、管理员可强制导入；同脚本或同名同版本已在库时拒绝重复导入（更新走编辑），仓库列表按 URL/脚本哈希/同名同版本标记已导入。`GET /v1/me/audio-sources` 只向已登录 App 返回已启用音源的元数据（不含脚本），禁用音源不对普通用户可见；播放地址由服务器解析后返回。因此管理路径的请求体上限需放宽到 16m（5 MB 脚本 JSON 转义后的信封，见下）。

Nginx 需要为管理页面单独保留管理员会话，App API 仍需清除 Cookie。示例配置片段应放在目标域名的 HTTPS server 块内。

```nginx
location = /imun/admin { return 302 /imun/admin/; }
location ^~ /imun/admin/ {
    client_max_body_size 16m;
    access_log off;
    proxy_pass http://127.0.0.1:18123/admin/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Cookie "imun_admin_session=$cookie_imun_admin_session";
    proxy_cookie_path /admin/ /imun/admin/;
    proxy_set_header Authorization "";
    proxy_read_timeout 130s;  # repo-list single-flight can take ~50s, backup longer; 40s cut both into 504s
}
```

概览统计故障仅记录状态码和接口模板。流量从本次部署时间起计算，每 30 秒或打开概览时持久化，时间按 UTC+8 显示。设置按单个服务进程运行。若站点前置 CDN，需要正确配置受信任的真实来源 IP，避免多个设备共用同一节点限制。注册开关同时受 `REGISTER_ENABLED` 约束。禁用用户会使其旧登录失效，重新启用后需要重新登录。

在“设置”中创建的 SQLite 备份位于 `/opt/imun/data/backups/`，轮换保留 10 份，仅服务器本地可读。每次备份都执行数据库完整性校验，服务器故障可能同时影响原件和本机备份，重要备份应另行保存到受控位置。

### 平台模式

默认使用两家平台的公开目录。平台管理里的官方站点链接供管理员前往咨询或申请合作。后台没有第三方个人账号扫码登录。仅在取得平台允许分发的目录后，可将已归一化的歌单 JSON 放在 `/opt/imun/partners/netease.json` 或 `/opt/imun/partners/qishui.json`，使容器进程有只读权限，重启服务后再选择“合作目录”。格式包含 `provider`、许可参考编号 `reference`、带时区的 ISO 到期时间 `expires` 和符合歌单详情接口的 `playlists` 数组。文件只允许曲目目录元数据，不应包含口令、登录会话或音频地址。页面显示的有效期取自文件声明，服务不代替运营者核实平台授权。文件格式不正确或到期后不会继续提供合作目录。电台、场景维持公开读取。可以分别暂停两个来源。
