# 宙斯小说网插件

通过 `tw.zhswx.com` 网页接口提供搜索、详情、完整目录和正文读取。

- 源站为繁体中文，输出统一转换为简体中文。
- 搜索：`/list/{keyword}.html`。
- 详情：`/book/{id}.html`。
- 目录：`/chapter/{id}.html` 单页完整目录。
- 正文：`/read/{id}_{chapterid}.html`。
- `0.1.1` 修复无显式段落标签页面的正文换行被压平问题。

## 2026-12-05 修复记录

2026-12-05 修复：站点已恢复服务端渲染，`https://tw.zhswx.com` 直连 200（`www.zhswx.tw` 仍 ConnectError），旧配置 `proxy: always` + `browser: required` 反而拿到 176 字节空壳。已改回 HTTP + `proxy: auto`，正文容器由「第一个匹配 font-size/line-height 的 div」（广告位）改为「文本量最大」。实网体检 `search=1 toc=2495 chars=2491 5094ms`。
