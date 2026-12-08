# bqg_info — 笔趣阁info

- **站点**：<https://www.bqg.info>
- **插件版本**：0.1.0
- **能力**：`search` / `detail` / `toc` / `chapter`
- **来源**：由 so-novel 规则种子 `www_bqg_info`（`bundle/rules/main.json`）重写为原生插件
- **适配基线**：2026-12-05 实网取证

## 传输层要点

| 项 | 值 | 说明 |
|---|---|---|
| `proxy.mode` | `always` | 部分出口 IP（含容器直连）会被 reset，必须走代理 |
| `rateLimit.perHostConcurrency` | `3` | 单测分档表要求非 high_capacity 站为 3 |
| `rateLimit.minIntervalMs` | `600` | 防止搜索被服务端限速 |
| `auth.mode` | `none` | 全站免费、无登录 |

**搜索必须带 `Referer`**：`GET /search/?searchkey=<kw>` 在缺少 `Referer: https://www.bqg.info/` 时服务端会直接断开连接（httpx 报 `RemoteProtocolError: Server disconnected without sending a response`）。`source.py` 的 `search()` 已固定下发该头。

**出口 IP 敏感，必须走代理**：本机直连可访问，但远端容器（`本地测试`）直连 `https://www.bqg.info/` 会被
`ConnectError: [Errno 104] Connection reset by peer` 直接断开，经代理（`http://192.168.31.233:7890`）则
返回 200（首页 40,367 B、搜索页 8,958 B）。因此 `metadata.yaml` 用 `proxy.mode: always`，
不能依赖直连。

**搜索间隔靠 `Set-Cookie: ss_search_delay=1` 实现，所以 `auth.cookieDomains` 必须为空**：
搜索响应会下发 `ss_search_delay=1`（船说 CMS，`Max-Age` 30 秒）。宿主的 `CookieStore` **只存键值、
不存 `Max-Age`/`Expires`**，一旦 `metadata.yaml` 里声明了 `cookieDomains`，这个标记会被当成永久
cookie 持久化到 `backend/config/cookies/bqg_info.json`，之后每次搜索都带着它，站点永远判定
“还在间隔中”——表现为搜索恒 0 命中且**不会自我恢复**。全仓库其余免登录三方插件都写
`cookieDomains: []`，原因就在这里。保留 `cookieDomains` 声明时还发现过 `{"cookies":
{"www.bqg.info": {"ss_search_delay": "1"}}}` 这样的脏文件，排障时需一并删除。

冷却响应是一个 59 字节的 alert stub：
`<script>alert("搜索间隔: 30 秒");window.history.go(-1);</script>`，页面里没有任何结果卡片。
这与 `rateLimit.minIntervalMs` 无关（那个只管请求发出速率）。`search()` 命中该 stub 后**不重试**，
否则会把 30 秒窗口重新计时。

## 页面结构

### 搜索 `GET /search/?searchkey=<kw>`

结果卡片是 `div.book-coverlist`：

- 书名与链接：`h4 a[href]`（`href` 形如 `/book/116093/`）
- 作者：`small`（**不在 `p` 里**，个别卡片为空）
- 简介：`div.caption p`
- 封面：`a.cover_46f` 的 `style="background-image:url(...)"`（本站用 `thumbnail` 类名承载同一属性，源码同时兼容）

**排序陷阱**：站点的搜索结果以同人、续写、诸天流为主，正主书常常垫底。以《庆余年》为例，实测 5 条命中的顺序是：

```
影视：反派人生从庆余年开始   /book/116093/
诸天：从庆余年开始修行之旅   /book/94711/
从庆余年开始倒反天罡         /book/93581/
从庆余年开始核爆诸天         /book/76203/
庆余年                       /book/169/      ← 正主，末位
```

`search()` 因此把结果重排为 `exact + fuzzy + rest`，精确书名命中的《庆余年》置顶后再 `enrich_search_items_from_detail(limit=1)`，只对首条补 `author`/`bookStatus`/`chapterCount`/`lastChapter`/`kind`。

### 详情 `GET /book/{id}/`

- `meta[property="og:novel:book_name"]` → `name`
- `meta[property="og:novel:author"]` → `author`
- `meta[property="og:novel:category"]` → `kind`
- `meta[property="og:novel:status"]` → `bookStatus`（连载/完本，独立字段，不塞进 `kind`）
- `meta[property="og:novel:latest_chapter_name"]` → `lastChapter`
- `meta[property="og:novel:update_time"]` → `updateTime`
- `meta[property="og:description"]` → `intro`
- `meta[property="og:image"]` → `coverUrl`

**`og:image` 有重复域名 bug**，实测原值是：

```
https://www.bqg.infohttps://www.bqg.info/images/0/169/169s.jpg
```

`_clean_cover()` 用 `^(https?://[^/]+)(https?://.+)$` 剥掉前缀那一份，返回 `https://www.bqg.info/images/0/169/169s.jpg`。

**目录内联在详情页**，所以 `tocUrl` 就是 `bookUrl` 本身，`chapterCount` 一次请求即可算出（`len(_catalog_links(...))`），不必为计数再抓一次目录页。

### 目录（同页解析）

页面里有两个 `<dl>`：

1. `dl.panel-chapterlist`：12 条**倒序**的「最新章节」预告区，必须跳过。
2. `dl#newlist > dd > a`：**正序**完整目录，首条「楔子 一块黑布」`/read/169/447066.html`，末条「只为心中那朵小白花写在《》结束后」`/read/169/454146.html`，实测 **785 章**。

`_catalog_links()` 优先取 `dl#newlist > dd > a[href]`；老镜像若没有 `#newlist`，兜底取第二个 `<dt>` 之后的 `<dd> a`。取链接时用 `/read/{book_id}/` 前缀做归属校验，避免把推荐位串进来。

### 正文 `GET /read/{id}/{chapterId}.html`

- 章名：`h1.readTitle`
- 正文容器：`div#booktxt`（兜底 `#content`）
- 同章分页：`a#linkNext`

**同章分页判定靠 stem**：第 1 页的 `a#linkNext` 指向 `/read/169/447066_2.html`（同 stem），第 2 页指向 `/read/169/447074.html`（下一章，stem 不同）。`_chapter_stem()` 去掉 `.html` 后再剥掉末尾的 `_<数字>`，只比 stem 相等才继续，最多拼 10 页；末章没有 `a#linkNext`，循环自然结束。

## 水印治理

每页正文都夹两条水印。

### 1. 明文水印（交给 `adPatterns`）

```html
<p>[笔趣阁信息]:bqg.info 超级好记！</p>
```

`metadata.yaml` 里对应：

```yaml
adPatterns:
  - "^\\[笔趣阁信息\\]:bqg\\.info 超级好记[！!]$"
```

`content_purify.compile_ad_patterns()` 会把每条规则包成 `(?:p)` 再以 `(?im)^.*(?:p1|p2).*$` 整行匹配，所以这里的 `^...$` 是冗余但安全的写法，作用域被严格限定在这一句，不会误删正常段落。

规则的反例回归（必须不命中）：`“我是说真的。”`、`bqg.info 是一个网站名出现在正文里`、`B 超结果显示一切正常`。

### 2. 同形字水印（插件内清除）

```html
<p>🅑&nbsp;&nbsp;q&nbsp;&nbsp;g.𝙄n&nbsp;&nbsp;f&nbsp;&nbsp;𝑂</p>
<p>𝐵&nbsp;&nbsp;𝑄&nbsp;&nbsp;𝐺.𝑰n&nbsp;&nbsp;f&nbsp;&nbsp;𝑂</p>
<p>𝐵𝑸𝐺.𝙸nf𝑂</p>
```

这些字符横跨数学字母数字（`𝙄` `𝑂` `𝑰` `𝑸` `𝑮` `𝑩` `𝑵`…）与圆圈/反白字母（`🅑` `Ⓠ` `🅖` `🅞`…）多个区块，**NFKC 归一化无法统一**：

```
'🅑\xa0\xa0q\xa0\xa0g.𝙄n\xa0\xa0f\xa0\xa0𝑂'  →  NFKC  '🅑  q  g.In  f  O'  →  squeezed '🅑qg.info'   ✗
'𝐵𝐐ⓖ.𝑰nf𝑂'                                    →  NFKC  'BQg.InfO'         →  squeezed 'bqg.info'   ✓
'𝙱Ⓠ🅖.𝙄nf🅞'                                    →  NFKC  'BQ🅖.Inf🅞'       →  squeezed 'bq🅖.inf🅞'  ✗
```

改用 **Unicode 字符名折叠**：对每个字符取 `unicodedata.name(ch).rsplit(" ", 1)[-1]`，只接受长度为 1 且落在 `A`–`Z` 的尾段，折叠成小写 ASCII。ASCII 字母数字与 `.` 直通，空白丢弃，出现 CJK、标点或没有字母名的 emoji 就整串作废。

判定条件：原文 `len <= 64`、折叠结果 `len <= 16`、且严格等于 `bqg.info`。这样可以把 `bqg.info 是一个网站名`、`B 超结果显示一切正常`、`第一章 故事会` 全部挡在门外（含 CJK 即拒绝），同时稳定命中上面五种字形变体。

## 已验证事实（2026-12-05）

| 项 | 实测值 |
|---|---|
| 搜索《庆余年》 | 200 / 10,652 B / 5 条命中 |
| 详情 `/book/169/` | 200 / 117,813 B，`og:novel:author=猫腻`、`og:novel:category=历史小说`、`og:novel:status=连载` |
| 目录 | 785 章，首「楔子 一块黑布」、末「只为心中那朵小白花写在《》结束后」 |
| 第 1 章 | 双页拼接，36 + 34 段，两条水印均被清除 |
| 末章 | 无 `a#linkNext`，9 段 1877 字 |

同一个种子还验证过《凡人修仙传》（9 条命中，正主末位 `/book/1389/`）与《诡秘之主》（7 条命中），排序行为一致。
