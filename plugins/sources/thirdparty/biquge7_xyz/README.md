# 新笔趣阁（biquge7_xyz）

- Plugin ID: `biquge7_xyz`
- Domain: `www.biquge7.xyz`
- Base URL: `https://www.biquge7.xyz`
- Auth: none
- Content: free
- Proxy: `auto`（直连可用）
- Version: `0.1.0`

## 页面结构（2026-12-07 实网取证）

| 阶段 | 请求 | 容器 |
|---|---|---|
| search | `GET /search?keyword=<kw>&page=<n>` | `div.tui_1_item` |
| detail | `GET /{bookId}` | `meta[property="og:novel:*"]` + `div.detail` |
| toc | 同上（单页目录） | `div.list ul li a[href]` |
| chapter | `GET /{bookId}/{chapterId}` | `div.text` |

搜索卡片：`div.item_title div.title a`（书名 + 链接）、`div.title span.author`
（作者）、`img[src]`（封面，走 `cdn.biquge7.top`）、`div.item_title p`（简介）。

## 现场避坑

- **`og:url` 是历史域名**：详情页的 `og:url` 与 `og:novel:read_url` 都写着
  `https://www.biquge9527.com/...`。插件一律用调用方传入的
  `https://www.biquge7.xyz/{bookId}` 重新规范化 `bookUrl`/`tocUrl`，
  避免宿主把死域名写进订阅。
- **目录是单页**：实测 2467 章（《凡人修仙传》）与 781 章（《庆余年》）
  都在同一个 `div.list` 块内正序返回，页面没有分页控件，插件不构造伪造分页。
- **搜索页字段不全**：只给书名、作者、封面、简介。`bookStatus`、
  `chapterCount`、`lastChapter` 必须从详情页取，因此排序后的第 1 条会走一次
  `detail()` 补全（`enrich_search_items_from_detail`，`limit=1`），保证订阅就绪。
- **正文无水印**：抽样第 1 / 400 / 781 章，正文首尾均为正常小说文本，
  未发现固定站点水印行，故 `adPatterns` 留空（只有占位章
  「正在手打中，请稍等片刻」这类真实短正文，由插件按原文返回）。
- **同章分页**：实测第 1 章与第 1200 章均为单页，无 `(1/2)` 标记；
  `chapter()` 仍保留 `下一页` + stem 相同的安全分页逻辑（上限 10 页），
  若站点将来对大章分页也能正确拼接。

## 实网验收（2026-12-07）

- 搜索「庆余年」→ 3 条，首条精确命中 `/34891`，作者「猫腻」。
- 详情：`og:novel:*` 全字段（类别「穿越历史」、状态「完结」、
  更新 `2017-08-05 17:55:55`、最新章节「第七卷 朝天子 后记」）。
- 目录 781 章，首章「第一卷 在澹州 楔子 一块黑布」，末章「第七卷 朝天子 后记」。
- 正文抽样：首章 4639 字；第 400 章 8288 字；第 781 章 373 字（作者后记）。

## Fixture Smoke

离线 fixtures 用《庆余年》（`/34891`，单页 781 章）保存搜索页、详情/目录页与第 1 章正文。
`smoke.yaml` 声明 `complete: true`、`expectedCount: 781`、首尾章标题、
URL 唯一与连续 index，以及正文最小长度。

```powershell
cd backend
..\.venv\Scripts\python.exe scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/biquge7_xyz
..\.venv\Scripts\python.exe -m app.source_plugins.smoke ../plugins/sources/thirdparty/biquge7_xyz
```
