# 按需生成离线架构图

仅供手动试用。此页不注册技能，不改 Agent 入口、产品依赖或 CI。协作与授权沿用 [AGENTS.md](../AGENTS.md)。图只说明输入的关系，不能证明代码、审批或运行状态。

使用 [Archify v3.4.0 的 archify.zip](https://github.com/tt-a1i/archify/releases/download/v3.4.0/archify.zip)，对应[固定源码 50e924b](https://github.com/tt-a1i/archify/tree/50e924bcff4a9c89feb831b3ba94539e9cd84f72)。发布标签未签名，须核对以下 ZIP 摘要。版本或摘要变化后先复核。

## 只渲染随包的合成 Web 应用

在仓库外、已断网且不含项目和凭据的隔离目录操作。空目录只放上述 ZIP，使用已有 Bash、Node.js 24、unzip 和 sha256sum。缺少条件就停止。以下命令不负责隔离网络。

```bash
set -eu
umask 077
echo '559015d0ad1e863ad381d6fe42c0b7362a966a5d3ac41b161681603213dfa799  archify.zip' | sha256sum -c -
test ! -e archify
mkdir out
unzip -q archify.zip archify/{NOTICE,LICENSE,LICENSE-MIT,THIRD_PARTY_NOTICES.md} \
  archify/assets/template.html 'archify/locales/*.json' archify/examples/web-app.architecture.json \
  'archify/renderers/architecture/*.mjs' 'archify/renderers/shared/*.mjs' \
  archify/scripts/check-render-output.mjs archify/story/vendor/html-parser.mjs \
  archify/explainer/{chart-series,check,diagrams,inline,page-bundle,parse,revision}.mjs archify/explainer/reader.js
node_bin=$(command -v node)
env -i LANG=C.UTF-8 "$node_bin" --permission '--allow-fs-read=*' --allow-fs-write="$PWD/out" \
  archify/renderers/architecture/render-architecture.mjs archify/examples/web-app.architecture.json out/web-app.html
test -s out/web-app.html
env -i LANG=C.UTF-8 "$node_bin" --permission '--allow-fs-read=*' \
  archify/scripts/check-render-output.mjs out/web-app.html > out/check.json
grep -q '^  "ok": true,' out/check.json
```

核对检查结果和非空的 `out/web-app.html`。在允许打开本地文件的离线浏览器中查看 Sample Web App（10 个节点、9 条连接）。页面含外部反馈链接，无需点击。

渲染器会核对各级父目录，读权限覆盖进程可见文件。不要在真实工作区运行，不传项目目录、规范、日志或凭据，不使用远程品牌图标或仓库证据。无需安装、更新、扫描或 PR 集成。输出留在仓外，用完移除该临时目录即可。
