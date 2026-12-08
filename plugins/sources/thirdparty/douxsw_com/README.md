# 抖音小说-笔趣阁手机站（douxsw_com）

- Plugin ID: `douxsw_com`
- Domain: `m.douxsw.com`
- Base URL: `https://m.douxsw.com`
- Auth: none
- Content: free
- Proxy: `auto`（直连可用）
- Version: `0.1.0`

## 页面结构（2026-12-05 实网取证）

| 阶段 | 请求 | 容器 |
|---|---|---|
| search | `POST /search/`，`searchkey=<kw>`，需 `Referer` | `div.bookbox` |
| detail | `GET /bqg/{bookId}/` | `meta[property="og:novel:*"]` |
| toc | 同上 + `/bqg/{bookId}_2/` … `_N/` | 第二个 `div.recommend > div.directoryArea`（`h2` 含「正文」） |
| chapter | `GET /bqg/{bookId}/{chapterId}.html` | `div#chaptercontent` |

搜索卡片：`h4.bookname > a`（书名 + 链接）、`div.bookimg > img`（封面）、
`div.author`（`作者：` / `类型：` 两个 label）、`div.update > a`（最后章节）。

## 现场避坑

- **搜索限流（站点侧，按出口 IP 计数）**：连续两次搜索，第二次会返回约 60 字节的空壳页
  （`<title>小说搜索…</title>` 但无结果）。插件在首次无结果时
  `await asyncio.sleep(1.5)` 重试一次；audit/probe 脚本必须间隔 1.2s 以上。
  若短时间连续发起多次搜索，站点会直接下发放大版空壳：
  `<script>alert("搜索间隔: 120 秒");window.history.go(-1);</script>`（60 字节）。
  **这是站点强制冷却，与 `rateLimit.minIntervalMs` 无关**：实测同一出口 IP 在一次成功搜索后
  立即重搜即被拒绝，必须静置 120s 以上才能恢复。因此本插件的实网体检不能连续重跑，
  两次验收之间至少要隔 2 分钟。
- **搜索间隔靠 `Set-Cookie: ss_search_delay=1` 实现，所以 `auth.cookieDomains` 必须为空**：
  两站的搜索响应都会下发 `ss_search_delay=1`（船说 CMS，`Max-Age` 30 或 120 秒）。
  宿主的 `CookieStore` **只存键值、不存 `Max-Age`/`Expires`**，一旦 `metadata.yaml` 里声明了
  `cookieDomains`，这个标记会被当成永久 cookie 持久化到 `backend/config/cookies/<plugin_id>.json`，
  之后每次搜索都带着它，站点永远判定“还在间隔中”——表现为搜索恒 0 命中，**且不会自我恢复**。
  全仓库其余免登录三方插件都写 `cookieDomains: []`，原因就在这里。
- **冷却响应是一个 60 字节的 alert stub**：
  `<script>alert("搜索间隔: 120 秒");window.history.go(-1);</script>`。
  `search()` 识别到 `搜索间隔` / `window.history.go(-1)` 就立即返回空、**不重试**；
  真的遇到空白页才保留 `sleep(1.5)` 重试一次。
- **代理模式用 `auto`**：直连与代理出口都能访问，不需要强制走代理（与 `bqg_info` 不同，
  那个站会 reset 容器的直连出口 IP，所以 `bqg_info` 用 `always`）。
- **必须带 `Referer`**：不带的 POST 命中空壳。
- **目录页有两个 `div.recommend`**：
  - 第一个内含 `div#chapterlist.directoryArea`，是「最新章节」**倒序**预告区
  - 第二个 `h2` 文本含「正文」，才是正序目录
  直接选 `div.directoryArea` 会把倒序预告混进目录。
- **分页参数**：`<select id="indexselect">` 的 `<option value>` 为
  `/bqg/{id}/`、`/bqg/{id}_2/` … `/bqg/{id}_28/`（数字后缀，无前导下划线）。
  每页固定 20 章，末页 < 20。
- **`chapterCount` 来源**：末个 `<option>` 文本自带区间上界，如
  `541 - 544章` → `544`。已用 28 页全量遍历核对：**严格相等**，
  因此 `detail()` 不需要额外请求。
- **`og:description` 带前缀脏字**：真实值为 ` &gt;　　字节算法总架构…`，
  必须 `.lstrip("> \u3000")` 并去掉首尾空白。
- **`og:novel:read_url` 指向第一章**，不是目录页；`tocUrl` 必须直接用
  `book_url`。
- **同章分页**：`p.Readpage > a#pt_next` 的 `href` 才可信：
  - 第 1 页 → `..._2.html`（同 stem `377896218`）
  - 第 N 页 → 下一章真实 URL（stem 不同）
  插件按「去掉 `_N` 后缀后 stem 相同」判断是否继续，最多 10 页。
  实测第 538 章两页拼接 1977 + 1647 = 3624 字，无重复无截断。
- **正文页标题**：没有 `h1`/`h2`，标题在 `<title>` 的第一段
  （`第一章 …（1 / 2）_书名_站点`）与 `header#top span.title`。
  插件优先取 `<title>` 首段，并用 `（N / M）` 正则剥掉分页标注。

## 实网验收（2026-12-05）

- 搜索「是谁让他重生的」→ 1 条命中 `/bqg/1382082/`，作者「露水白霜」、类型「都市」。
- 详情 `og:novel:*` 全字段；状态「连载」、更新 `2026-09-27 11:49:51`。
- 目录 28 页全量遍历 **544 章，耗时 21.8s**（含脚本 sleep 7s，真实网络约 14.8s；
  宿主 `toc` 预算 `max(8, 25) = 25s`）；首章「第1章 你好，2001」，
  第 20/21 章跨页边界正确，末三章「第537章」「第538章」「请假一天」。
- 正文抽样：第 1 章 1270 字 / 53 段、第 435 章 1604 字 / 54 段、
  第 538 章两页 3624 字 / 140 段。三处首尾均为正常小说文本，
  **未发现固定水印行或站点广告整行**，因此不写 `adPatterns`。

## 覆盖率价值

《是谁让他重生的？！》原本只有 `qianyezw_com` 覆盖 185 章，本站覆盖 **544 章**，
是聚合订阅的主要可读来源。

## Fixture Smoke

离线 fixtures 用排行榜第 10 名《人在港综，你管这叫卧底？》（`/bqg/1086516/`，
20 页、394 章），完整存下搜索页、20 个目录页、第 1 章两页正文。
`smoke.yaml` 声明 `complete: true`、`expectedCount: 394`、首尾章标题、
URL 唯一与连续 index；`extraFixtures` 覆盖全部目录分页与同章第二页。

```powershell
cd backend
..\.venv\Scripts\python.exe scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/douxsw_com
..\.venv\Scripts\python.exe -m app.source_plugins.smoke ../plugins/sources/thirdparty/douxsw_com
```
