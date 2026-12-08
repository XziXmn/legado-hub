# 爱看小说（m_2kk_la）

- Plugin ID: `m_2kk_la`
- Domain: `m.2kk.la`
- Base URL: `http://m.2kk.la`（`https` 握手失败）
- Auth: none
- Content: free
- Proxy: `auto`（直连可用）
- Version: `0.1.0`

## 页面结构（2026-12-07 实网取证）

| 阶段 | 请求 | 容器 |
|---|---|---|
| search | `POST /search.php`，`searchkey=<kw>`，需 `Referer` | `div.hot_sale` |
| detail | `GET /ks{bookId}/` | `div.synopsisArea_detail` + `p.review` |
| toc | `GET /ks{bookId}/all.html` | `div#chapterlist a[href]` |
| chapter | `GET /ks{bookId}/{chapterId}.html`（+ `_2`、`_3`） | `div#chaptercontent` |

搜索卡片：`p.title`（书名）、`p.author`（`作者：`）、`p.review`（`简介：`）、
`img[src]`（封面）、`a[href]`（`/ks{bookId}/`）。

## 现场避坑

- **`https` 不可用**：`https://m.2kk.la` 报
  `[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE]`，插件固定 `http://`，
  并把 `m.2kk.la` / `2kk.la` 都声明进 `domains`。
- **详情页的 `div#chapterlist` 是倒序预告**：只有 10 条「最新章节」，
  不能拿来当目录，也不能用来数章节。完整正序目录在 `all.html`，
  插件 `detail()` 会额外抓一次 `all.html` 统计 `chapterCount`，
  以满足订阅就绪门禁（不能把预告条数当章节数）。
- **`all.html` 是单页**：实测 2565 章（《凡人修仙传》）与 813 章（《庆余年》）
  都在同一个 `div#chapterlist` 内正序返回，页面无分页控件。
- **搜索不支持翻页**：`page=2`/`page=3` 返回与第 1 页完全相同的 100 条，
  因此 `search()` 在 `page > 1` 时直接返回 `[]`，避免重复结果。
- **同章分页**：首章《凡人修仙传》真实存在 3 页：
  `/ks24822/9853228.html` → `_2.html` → `_3.html`，最后一页导航变成
  「下一章 /ks24822/9853229.html」。插件只按
  「去掉 `_N` 后缀后 stem 相同」继续拼接，上限 10 页。
  实测拼接 889 + 847 + 834 = 2570 字，无重复。
- **正文水印**：每页都有 `最新网址：m.2kk.la` 页眉/页脚，以及分页页尾
  `（本章未完，请点击下一页继续阅读）`。两者已作为精确字符串同时写入
  `metadata.yaml` 的 `adPatterns` 与 `chapter()` 内的防御性清洗，
  均为站点原文，不含无界 `.*` 与正文常用词。
- **页首分页标注**：正文首行是 `第一章 山边小村 (第1/3页)`，
  插件用 `[（(]第?\s*\d+\s*/\s*\d+\s*页?[）)]` 精确剥离该标注，
  并丢弃与标题完全相同的行。

## 实网验收（2026-12-07）

- 搜索「凡人修仙传」→ 100 条，首条精确命中 `/ks24822/`，作者「忘语」。
- 详情：书名「凡人修仙传」、作者「忘语」、类别「武侠仙侠」、状态「完本」、
  更新 `2018-08-22T05:18:04`、最新章节「忘语新书《玄界之门》」。
- 目录 2565 章，首章「第一章 山边小村」，末章「忘语新书《玄界之门》」。
- 正文抽样：第 1 章 3 页拼接 2570 字；三页首尾均为正常小说文本。

## Fixture Smoke

离线 fixtures 用《凡人修仙传》（`/ks24822/`，单页 2565 章）保存搜索页、
详情页、完整目录页与第 1 章的全部 3 页正文。
`smoke.yaml` 声明 `complete: true`、`expectedCount: 2565`、首尾章标题、
URL 唯一与连续 index、正文最小长度，并用 `extraFixtures` 覆盖 `_2`/`_3` 两页。

```powershell
cd backend
..\.venv\Scripts\python.exe scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/m_2kk_la
..\.venv\Scripts\python.exe -m app.source_plugins.smoke ../plugins/sources/thirdparty/m_2kk_la
```
