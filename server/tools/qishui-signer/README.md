# 汽水应用签名服务（宿主机）

`/luna/pc/search/*` 只认 PC 客户端原生组件生成的 `x-helios` / `x-medusa`
签名头。网页版 bdms.js 的 `a_bogus` + 登录 cookie 实测仍回空 body /
`empty_search`（国内、海外出口都一样，2026-12-18 实测）；带上
helios/medusa 后同一请求返回 20 条登录态搜索结果。

签名只能由官方客户端自带的 `bdms.node`（底层 `metasecml.dll`，Windows
二进制）生成。服务器是 Linux，用 Wine 跑 Windows 版 Node 加载它，
抽成只监听 `127.0.0.1:18125` 的小服务，imun 容器（host 网络）经
`QISHUI_SIGNER_URL` 调用。签名覆盖 URL + 全部请求头（含 Cookie），
所以服务只绑本机回环，另可设 `QISHUI_SIGNER_TOKEN` 做 Bearer 校验
（imun 侧同名环境变量）。

## 安装（服务器宿主机，一次）

```bash
apt-get install -y wine64   # 已装则跳过；wine 9.0 实测可用
mkdir -p /opt/imun/qishui-signer/app.asar.unpacked
cd /opt/imun/qishui-signer
# 官方 PC 客户端 smallPackage（只取签名组件两个文件）
curl -sL -o soda.tgz https://lf-luna-release.qishui.com/obj/luna-release/4.0.0/604844871/SodaMusic-v4.0.0-official-win32_x64.tgz
tar xzf soda.tgz app.asar.unpacked/bdms.node app.asar.unpacked/metasecml.dll
rm soda.tgz
# Windows 版 Node（只取 node.exe）
curl -sL -o node-win.zip https://nodejs.org/dist/v22.14.0/node-v22.14.0-win-x64.zip
unzip -o -q node-win.zip 'node-v22.14.0-win-x64/node.exe'
mv node-v22.14.0-win-x64/node.exe . && rm -rf node-win.zip node-v22.14.0-win-x64
cp <repo>/server/tools/qishui-signer/signer-service.mjs .
cp <repo>/server/tools/qishui-signer/qishui-signer.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now qishui-signer
curl -s http://127.0.0.1:18125/healthz   # {"ok":true}
```

客户端版本更新时换 smallPackage 链接里的版本号即可，接口不变。
imun 容器环境变量（可选）：`QISHUI_SIGNER_URL`（默认
`http://127.0.0.1:18125/sign`）、`QISHUI_SIGNER_TOKEN`（与服务一致）。

签名服务不可用时汽水搜索自动回落公开歌单语料，不影响其他功能。
