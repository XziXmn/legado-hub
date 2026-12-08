# 缺小说 (quexs_org)

- 站点：`http://www.quexs.biz`（`www.quexs.org` 是同一站点的入口，页面内链接一律指向 `.biz`）
- 类型：简体中文 HTML 站，无登录、无 Cloudflare 挑战
- 访问层：四段全部 `ctx.access.http`
- 模板：与 `qiexs_cc`（企鹅小说）同一套 CMS，解析结构一致，但正文分页策略不同

## 链路

| 阶段 | 请求 | 说明 |
|---|---|---|
| 搜索 | `GET /search?keyword=` | **必须用 GET**，见下 |
| 详情 | `GET /kan/{slug}.html` | OpenGraph 元数据齐全；`tocUrl` 就是详情页自身 |
| 目录 | 同详情页 `#list-chapterAll` | 正序完整目录；上方另有倒序「最新章节」预览块 |
| 正文 | `GET /kan/{slug}/{n}.html` | **同章分页必须合并**，单页只有约 650 中文字符 |

## 解析注意（两个关键坑）

1. **搜索只能用 GET**。页面上的表单是 `method="post" action="/search"`，
   但 POST（无论带不带 `_token` / `action`）返回的都是
   「关键词：的搜索结果有 570387 条」——关键词被丢弃、返回全库。
   `GET /search?keyword=凡人修仙传` 才会真正过滤（300 条）。
   注意 `GET /search?q=` 同样会退化成全库。
2. **正文分页的终点判定**。续页是 `{stem}_2.html`、`_3` …，
   越界请求不会 404，而是一直返回最后一页。
   可靠信号是 `#linkNext`：前几页没有它，**最后一页**才出现，
   且指向下一章（`/kan/{slug}/{n+1}.html`）。插件按这个信号停，上限 15 页。
   正文尾部还有一行用 `#` 分隔的反爬提示
   （「你看到的#内容#中#间#可#能#有缺失，退出#阅#读#模#式…」），
   过滤前要先去掉 `#`。

## 实网取证（2026-07-27）

- 搜索：`GET http://www.quexs.biz/search?keyword=小小凡人修仙传` -> 1 条精确结果
- 详情：`http://www.quexs.biz/kan/xiaoxiaofanrenxiuxianchuan.html`，小小凡人修仙传 / 至尊小宝
- 目录：同上 URL，**414 章**（编号 1..414 连续，无分页），首章「第1章 想要一个梦想」
- 正文：`.../1.html` + `_2` + `_3` + `_4` 合并后 **2790 字符**（单页 657 中文字符）

## 已知限制

- 同一本书 `qiexs_cc` 收录 628 章、本站只有 414 章。两站是不同的抓取副本，
  本站页面上没有任何分页或「查看更多」入口，414 就是本站暴露的完整目录。
- 站点没有收录《凡人修仙传》原作，smoke 关键词使用站内存在的「小小凡人修仙传」。
- 每章要多打 3-4 次请求（分页合并），比普通站慢。
- `www.quexs.org` 已写入 `metadata.domains` 用于识别站内链接，
  但 `baseUrls` 只写实测通过的 `http://www.quexs.biz`。

## 2026-12-05 停用（搜索接口失效）

`http://www.quexs.biz/search` 302 跳回首页；`https://www.quexs.biz/search?keyword=...` 两次实测均返回 69603 字节首页模板且 `h4.bookTitle` 恒为 0，搜索能力已废。
