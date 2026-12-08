# 天天看小说（ttkan_co）

- Plugin ID: `ttkan_co`
- Domain: `www.ttkan.cc`（旧 `www.ttkan.co` 已停服）
- Base URL: `https://www.ttkan.cc`
- Auth: none
- Content: free
- Version: `0.2.0`

## 页面结构（2026-12-05 实网取证）

| 阶段 | 请求 | 容器 |
|---|---|---|
| search | `GET /book/so/{keyword}.html` | `div.newbox > ul > li` |
| detail | `GET /book/{bookId}.html` | `meta[property="og:novel:*"]` |
| toc | `GET /book/chapter/{bookId}.html` | `div#catalog ul li a` |
| chapter | `GET /book/{bookId}/{chapterId}.html` | `div.txtnav` |

搜索卡片字段：`div.newnav > h3 > a`（书名 + 链接）、`a.imgbox > img[data-src]`
（封面，走 `img.cuoceng.com`）、`div.labelbox > label` 依次为作者 / 分类 /
连载状态、`ol.ellipsis_2`（简介）、`div.zxzj > p`（「最近章节」+ 最新章名）、
`div.zxzj > span`（更新日期）。

## 现场避坑

- **`GET /search?searchkey=` 返回 401 / 0 字节**，顶部搜索框表单接口已废，
  只能走 `/book/so/{keyword}.html`。
- 目录页顶部还有一个 `div.catalog > h3 书签` 块（内含空 `a#bookcase`），
  直接选 `li a` 会把它算成章节，必须限定 `div#catalog`。
- 目录页单页全量（《凡人修仙传》2601 条），没有分页参数。
- 正文页 `div.txtnav` 内先有 `h1`（章名）、`div.txtinfo`（日期 + `作者： XXX`），
  再是 `<p>` 段落；`div.page1 > a#linkNext` 是**下一章**，不是同章分页，
  所以不要追它。
- **必须直连**：`proxy.mode: always` 会让站点返回 403「Just a moment」
  （Cloudflare），metadata 里固定为 `proxy: never`。
- 目录末尾存在作者公告章（「请假」「新书宣传」等），正文可能只有几十字，
  属于站点真实内容，不是残缺正文；插件按目录原样保留，保证
  `chapterCount == len(toc)`。

## 实网验收（2026-12-05）

- 搜索「凡人修仙传」→ 1 条命中，书名 / 作者 / 分类 / 状态 / 最新章齐全。
- 详情 `og:novel:*` 全字段；`767.60万字`、`完本`、`2025-03-17`。
- 目录 2601 章，首章「呵呵！终于上架了！」，末章「忘语新书《玄界之门》」。
- 正文抽样：第 1 章 82 字（上架感言）、第 1000 章 3010 字、第 1500 章 3007 字、
  第 2601 章 42 字（公告）。第 1000 / 1500 章段落 43–61 段，无乱码、无截断、
  无站点水印行。

## Fixture Smoke

fixtures 为上述真实页面原件；`smoke/smoke.yaml` 声明 `complete: true`、
`expectedCount: 2601`、首尾章标题、URL 唯一与连续 index。

```powershell
cd backend
..\.venv\Scripts\python.exe scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/ttkan_co
..\.venv\Scripts\python.exe -m app.source_plugins.smoke ../plugins/sources/thirdparty/ttkan_co
```
