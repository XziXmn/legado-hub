# 速读谷

- Plugin ID: `sudugu_org`（历史 ID，保持稳定以免打断已有书源映射，不再随域名变更）
- Domain: `suduguu.com`（主域）、`sudugu520.com`（同模板镜像）
- Base URL: `https://www.suduguu.com`
- Mirror URL: `https://www.sudugu520.com`
- Source seed: so-novel `sudugu.org`（原始种子）
- Auth: none
- Content: free

## 域名轨迹

| 域名 | 现状（2026-12-03） | 处理 |
|---|---|---|
| `suduguu.com` | 主域，首页/搜索/详情/目录/正文全部 200 | 插件主基址 |
| `sudugu520.com` | 同模板镜像，书籍 ID 与主域独立（同一本书书号不同） | 仅作搜索兜底基址 |
| `sudugu.org` | 301 → `sudugu520.com` | 已从 `domains`/`baseUrls` 移除 |
| `sudugu.co` | 301 → `sudugu.cc`；`.cc` 是另一套模板（搜索走 `/modules/article/search.php`、书号不同），`/i/sor.aspx` 404 | 同上，不再接入 |

主域域名随家族轮换（`.org` → `sudugu520` → `suduguu`），换域时按「域名轨迹」表补一行，再重采 smoke fixtures。

## 站点模板要点

- 搜索/分类/详情共用 `.item > .itemtxt` 卡片：书名 `h3 > a`、作者 `p:nth-of-type(2) > a`（带 `作者：` 前缀，需清理）、
  状态与分类在 `p:first-of-type span`（倒序取带「小说」的那个再剥后缀）、最新章 `ul li:first-child a`、更新时间 `ul li:first-child i`。
- 详情页额外有 `h1 > i`（字数，如 `741.0万字`）和 `div.des`（简介）。
- 目录：`#list ul li a`，**每页固定 999 章**，超出部分在 `p-2.html`、`p-3.html`…，
  靠 `.pages a.gr` 文本为「下一页」跟随（末页无该链接自动停止）。
- 正文：`.con p`；长章节继续分页（`{id}-2.html`、`{id}-3.html`…），同样按「下一页」跟随，
  并用「去掉 `-N` 后缀的同一 stem」限制，避免跟到下一章。
- 正文末尾的 `(本章完)` 会剔除。
- 章节 id 存在空壳 interstitial 的历史问题，保留「正文为空则尝试 id+1」的回退；2026-12-03 抽样 18 章未复现。

## 发现页说明

站点有 `/xuanhuan/1.html` 等 14 个分类页，但按
[`source-plugin-contract.zh-CN.md`](../../../../docs/architecture/source-plugin-contract.zh-CN.md)
「普通镜像/爬虫书源只能暴露 search/detail/toc/chapter」，本插件**不声明 `explore`**。
排行榜页（`/topallvisit/*.html`）在新域已 302 回首页，也不再作为搜索兜底。

## 实网验证（2026-12-03）

在部署机容器内（走运行时 `proxy.mode=auto` + mihomo）用插件真实代码跑通：

| 阶段 | 结果 |
|---|---|
| search `凡人修仙传` | 1 条，1.5s，作者「忘语」，分类「仙侠」 |
| search `凡人修仙傳`（繁体） | 经 `ctx.to_simplified` 转简体命中同一条 |
| search 无结果词 | 返回 `[]`，不伪造候选 |
| detail `/128/` | 凡人修仙传 / 忘语 / 仙侠 / 741.0万字，封面与简介正常 |
| toc `/128/` | 2512 章（999 + 999 + 514），URL 唯一、index 连续 |
| chapter 第1章 | 4 页合并后 2513 字，标题「第1章 山边小村」 |
| chapter 第1257章 | 3255 字 |

## Fixture Smoke

`smoke/fixtures/` 覆盖 search / detail / toc / chapter，并额外带 2 个目录分页页
（`toc-2.html`、`toc-3.html`）与 3 个正文分页页（`chapter-2..4.html`），
把「目录按 999 章分页」「长章节多页合并」两条路径固化为回归。

```powershell
cd backend
python scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/sudugu_org
python -m app.source_plugins.smoke ../plugins/sources/thirdparty/sudugu_org
```
