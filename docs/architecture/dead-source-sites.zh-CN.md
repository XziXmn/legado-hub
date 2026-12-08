# 死源书站处理记录与复活动态监测

记录三方书源插件中"确认死亡并删除"的站点、删除证据，以及定期检索其复活/换域情况的机制。
本文件由维护者与每周巡检自动化共同维护：巡检发现变化时更新「六、巡检记录」。

配套工具：`dev-assets/probes/dead_site_revival_check.py`（巡检探针）、
`dev-assets/probes/audit_thirdparty_live.py`（全链路体检）、
`dev-assets/probes/capture_plugin_fixtures.py`（smoke fixtures 采集）。

## 一、处理惯例（删除门槛）

站点出现以下任一情况，且**三路取证一致**（本机直连、仓库代理、浏览器桥）后，按仓库惯例直接删除插件目录（含 smoke 资产）：

| 分类 | 判定标准 |
|---|---|
| `dns_dead` | 域名 NXDOMAIN / getaddrinfo failed，直连与代理出口均不解析 |
| `unreachable` | 直连与代理均连接超时/拒绝（多日多时段复测） |
| `cf_hard_block` | Cloudflare "Attention Required" 页，真实浏览器渲染后仍被拦（IP/指纹级封锁，非 JS 挑战） |
| `cf_challenge_unsolvable` | Cloudflare/Turnstile 挑战在受控 Chromium 中无法通过（连续多轮） |
| `waf_interactive_captcha` | 站点自研 WAF 要求交互式验证码，无法自动通过 |
| `site_moved_incompatible` | 站点 301 迁移后新站关闭核心入口（搜索/目录）或改版至解析器完全不兼容 |
| `mirror_dead_primary_alive` | 同站镜像域死亡而主域插件存活（无独立价值） |

删除前必须留存：死亡分类、取证日期、关键证据（HTTP 码/页面标题/DNS 结果）、
以及该站家族的域名轮换线索（写入下表），供日后复活监测。

不满足删除门槛的（如仅搜索后端暂时故障、单点超时），修复或保留并在 README 标注。

## 二、2026-09-15 删除清单

| 插件 ID | 站点名 | 原域名 | 死因分类 | 证据摘要 |
|---|---|---|---|---|
| `czbooks_net` | 小说狂人 | czbooks.net | `cf_hard_block` | 直连 curl 与浏览器桥均返回 "Attention Required!"（2026-09-15）；07-31 曾实网通过 |
| `uuread_tw` | UU阅读 | uuread.tw | `cf_hard_block` | 同上，首页即硬阻断（2026-09-15）；07-28 曾通过 |
| `twkan_com` | 台灣小說網 | twkan.com | `cf_challenge_unsolvable` | 浏览器桥渲染后 challenge 仍在；07-28 复测同样失败，连续多轮 |
| `xiaoshuohu_com` | 小说虎 | xiaoshuohu.com | `waf_interactive_captcha` | 全站 307 → `/WAF/VERIFY/CAPTCHA`，浏览器 12s 长等待仍停在 "Verify Yourself" |
| `yeban360_com` | 夜伴书屋 | yeban360.com | `site_moved_incompatible` | 301 → yybsw.com；新站 `search.asp` 返回"搜索君跑路咯"（搜索关闭），`/book/*` 页面 403 |
| `zhswx_tw` | 宙斯小说网 | tw.zhswx.com | `unreachable` | 直连与代理均 connection refused/超时 |
| `shumilou_co` | 书迷楼 | shumilou.co | `mirror_dead_primary_alive` | 403 空壳 JS 跳转页；同站 `shumilou_top` 插件实网通过 |
| `kks101_com` | 101看书网 | 101kks.com | `dns_dead` | `www.kks101.com` NXDOMAIN（07-28 已 empty_search，后彻底死亡） |

## 三、复活巡检机制

- **脚本**：`.venv/Scripts/python.exe dev-assets/probes/dead_site_revival_check.py`（仓库根目录执行）
- **判定**：对每个站点做两层检查——
  1. 域名直探：候选域名（原域名 + 常见 TLD 变体 + 家族已知新域）逐一 GET，分类
     `alive`（页面含站点签名）/ `cf_block` / `captcha` / `moved` / `dead`；
  2. 搜索引擎检索：用站点名 +「最新域名 / 小说」等关键词经 DDGS 检索，
     从结果中提取陌生域名并做签名验证。
- **代理**：自动读取 `backend/config/app_config.json` 的 `proxy.url`（与宿主同策略）。
- **报告**：`artifacts/dead-site-watch/<日期>.json`（全量）与 `latest.md`（摘要）。
- **计划任务**：每周一 09:00 自动运行（ZCode 自动化「每周定期搜索引擎搜索死源书站复活/换域名」）。
- **发现复活后的动作**：巡检只报告与更新本文件，不自动重建插件；重接需人工取证
  （按 `docs/architecture/source-plugin-contract.zh-CN.md` 完成适配 + smoke 资产 + 全链路验证）。

## 四、各站观察要点

| 站点 | 域名轨迹与线索 | 搜索关键词 |
|---|---|---|
| 小说狂人 | czbooks.net（CF 阻断）；繁中站，注意 czbooks.com/.tw 变体 | 小說狂人 czbooks 最新域名 |
| UU阅读 | uuread.tw（CF 阻断）；繁中站 | UU閱讀 uuread 最新网址 |
| 台灣小說網 | twkan.com（CF 挑战） | 台灣小說網 twkan |
| 小说虎 | xiaoshuohu.com（自研 WAF）；WAF 通过即可能整体复活 | 小说虎 xiaoshuohu |
| 夜伴书屋 | yeban360.com → yybsw.com（壳化）；留意 yybsw2/yybsw3 等家族轮换 | 夜伴书屋 yybsw 最新域名 |
| 宙斯小说网 | tw.zhswx.com / zhswx.tw（不可达） | 宙斯小说网 zhswx |
| 书迷楼 | shumilou.co 死，主域 shumilou.top 由 `shumilou_top` 插件覆盖；.co 复活意义低 | （随主域覆盖，低优先） |
| 101看书网 | 101kks.com / kks101.com 均死 | 101看书网 kks101 |

## 五、已复活/重接站点登记

> 2026-09-15 复查推翻了当日删除结论中的 5 项：直连取证看到的"死"多为出口 IP 差异，
> 代理路由 + 浏览器桥下站点实际存活。相关插件已恢复并适配（见下表），「二」表保留作历史记录。

| 站点 | 重接日期 | 适配方式 | 实网验证 |
|---|---|---|---|
| 小说狂人 `czbooks_net` | 2026-09-15 | 域名未变；CF JS 挑战在浏览器桥+代理下可通过，全链路改 `headless_browser`，`proxy.always` | ✅ 全链路通过（35s） |
| 宙斯小说网 `zhswx_tw` | 2026-09-15 | 站点按 TLS 指纹分流（非浏览器一律 404），全链路改 `headless_browser` + `proxy.always`，搜索路径补 URL 编码 | ✅ 全链路通过（27s） |
| 书迷楼 `shumilou_co` | 2026-09-15 | 同 czbooks（浏览器桥+代理可过挑战），目录 25 页分页靠浏览器逐页渲染，单页等待降至 2.5s | ✅ 全链路通过（134s，接近浏览器超时上限） |
| 小说虎 `xiaoshuohu_com` | 2026-09-15 | 域名未变；WAF 不拦内容路径（验证码仅出现在部分出口 IP 的新会话），`proxy.always` 即全链路可用 | ⚠️ 链路验证通过，但**可用性跟随代理出口节点**：部分出口被 WAF 拦（307 验证码），浏览器也无法绕过 |
| 夜伴书屋 `yeban360_com` | 2026-09-15 | 老站 yeban360.com 经代理出口仍存活（301→yybsw 只发生在部分出口的地理解析上），`proxy.always` 即全链路可用 | ⚠️ 链路验证通过（2446 章），同样**跟随代理出口节点**：部分出口被 301 到壳站 yybsw |

**仍然下线（复查后证据更精确）：**

| 站点 | 复查结论（2026-09-15） |
|---|---|
| 台灣小說網 `twkan_com` | 书页在受控 Chromium（等待 20s）中仍停留 "Just a moment"——CF managed challenge，非 JS 挑战；搜索引擎选源可拿到书 URL 但内容页无任何通道可取 |
| 101看书网 `kks101_com` | 搜索接口经代理可用（返回 10 条），但书页同样为 managed challenge，浏览器不可过；搜索通、正文不通，按残缺源规则不下发 |
| UU阅读 `uuread_tw` | 站点已改版：旧 `/book/*.html` 结构 404，新结构为数字 ID（`/{bookId}`、`/uu1/{book}/{chap}`）；且搜索 POST 被定点挑战。需要按新结构重新取证编写解析器（独立重造任务），非传输层适配可解决 |

## 六、巡检记录

- **2026-09-15**：初建。8 站删除当日取证：czbooks/uuread CF 硬阻断、twkan CF 挑战、
  xiaoshuohu WAF 验证码、yeban360→yybsw 壳化、zhswx 不可达、shumilou_co 空壳、kks101 DNS 注销。
  首轮巡检补充观察：
  - 走代理出口时 czbooks/uuread/kks101(101kks.com) 呈现 "Just a moment..."（CF JS 挑战），
    与直连的 "Attention Required" 硬阻断不同——若未来浏览器桥+代理能过挑战，存在重接空间。
  - `zhswx_tw` 与 `shumilou_co` 经代理**间歇性**返回真实站点（宙斯小说 56KB 真页 /
    书迷楼真首页），但同日多次复测又在真实站、验证码页、连接失败之间抖动
    （代理出口轮换所致）。二者列为「复活观察」对象，待出现稳定可达窗口再评估重接。
- **2026-09-15（复查）**：维护者反馈 czbooks 实际可用，触发全量重查。浏览器桥+代理路由下
  5 站存活并完成适配（见「五」）；twkan/kks101 确认为 CF managed challenge（真浏览器 20s
  仍拦）维持下线；uuread 确认站改版+搜索 POST 定点挑战，待重造。经验教训：**删除判定必须
  覆盖"直连/代理/浏览器桥"三路 × HTTP/浏览器两种通道**，仅直连取证会把出口 IP 差异误判为站死。

- **2026-12-05（三方源全量巡检）**：`dev-assets/probes/audit_thirdparty_live.py` 全量体检 31 个三方插件，
  原 16 通过 / 15 失败。本次修复 6 个、新停用 8 个，最终 **21 启用 / 10 停用**。
  - **修复并实网复测通过**（括号内为体检结果）：
    - `shuhaige_net` 0.1.4（search=17 toc=2451 chars=1831 7646ms）：搜索页 `#sitembox > dl` 本就含
      `coverUrl`/`intro`/`作者`/`状态`/`分类`/`字数`/`最新章节`/`更新时间`，0.1.3 只解析了书名与作者，
      逼得 `enrich_search_items_from_detail()` 为每条结果再抓一次详情页（约 206KB，内含 2451 章），
      叠加 `minIntervalMs: 1200` 后稳超 `search.sourceTimeoutSeconds = 8s`，表现为 8002ms 的 `timeout`。
      0.1.4 就地解析全部字段，仅在仍缺 `author` 时补 1 条（`limit=1, timeout=2.5`）。
      **另注**：该站首次 POST 会下发 `waf_sc` + `server_name_session` Cookie 并返回 1.4KB“错误提示”空壳，
      同一会话第二次 POST 才返回完整结果，所以手写探针必须复用 Cookie 会话，否则会误判为搜索已废。
    - `sudugu_org` 0.1.6（search=1 toc=2528 chars=2491）：`www.sudugu.org`/`www.sudugu.co` 变成裸域 301，
      `Location` 只剩 `https://www.sudugu520.com` 并丢弃原路径，导致目录恒空。迁主域到 `sudugu520.com`、
      备域到 `sudugu.cc`，新增 `_normalize_url()` 兼容历史链接。
    - `hjwzw_com` 0.1.4（search=1 toc=713 chars=3701）：搜索页模板改版，`span.wd10/wd7/wd9` 全部失效；
      改为兼容「精确命中返回详情页（`og:novel:*`）」与「模糊命中 `div.list-book` 卡片」两种形态。
    - `quanben5_com` 0.1.2（search=1 toc=2453 chars=11970 6705ms）：`search()` 对全部命中做详情 enrichment，
      每次多拉 337KB 目录页，越过 20s 超时；改为只 enrichment `exact or items[:3]`。
    - `shumilou_top` 0.1.3（search=6 toc=634 chars=1096）：正文改为 `<div id="chaptercontent" data-raw="<base64>">`
      由前端解码，补 base64 解码路径。
    - `zhswx_tw` 0.1.3（search=1 toc=2495 chars=2491 5094ms）：站点已恢复服务端渲染（`tw.zhswx.com` 直连 200，
      `www.zhswx.tw` 仍 ConnectError），撤掉 `proxy: always` + `browser: required`；正文容器改为取文本量最大者
      （原「第一个匹配」命中广告位，长度 0）。**该站从 2026-09-15 的删除清单中正式复活。**
  - **新停用（`enabled: false`，保留 `source.py` 与域名便于回滚）**：
    `quexs_org`（`/search` 恒返回首页模板）、`xinjianpan_com`（429 + Cloudflare 检查页）、
    `0xs_net`（双路 502）、`69shuba_tw`（403 human verification）、`96dushu_com`（CF challenge + 搜索 0 命中）、
    `aiqu654_com`（证书 hostname mismatch 且跳 `dns.google`）、`aishu99_com`（双路 ReadTimeout）、
    `ttkan_co`（403「正在验证浏览器」）。
  - **维持停用**：`xiaoshuohu_com`、`yeban360_com`。
  - 经验补充：`quexs_org` 这类「HTTP 302 跳首页 + HTTPS 返回首页模板」的站点，
    `h4.bookTitle` 计数为 0 是判定搜索能力已废的可靠信号，比状态码更有区分度。

- **2026-12-05（旧站换域核查与新站接入）**：对上一轮巡检停用的 10 个三方插件逐站实网核查换域，
  并接入 2 个新站。最终 **33 个三方插件 = 24 启用 / 9 停用**。
  - **迁域复活（1 站）**：`ttkan_co` 0.2.0。原 `www.ttkan.co` 已停，改接简体站
    `https://www.ttkan.cc`：搜索 `GET /book/so/{kw}.html`（旧 `/search?searchkey=` 已返 401 空响应）、
    详情 `/book/{id}.html`（`og:novel:*` 齐全）、目录 `/book/chapter/{id}.html`（单页全量 2601 条）、
    正文 `div.txtnav`。**`proxy.mode: never` 是硬要求**：直连 200 正常，走代理反被 CF 403。
    `rateLimit.perHostConcurrency` 维持 6（`test_thirdparty_rate_limits.py` 的 high_capacity 分档）。
    已通过 `validate_source_plugin.py` 与 fixture smoke（toc 2601 / chapter 3130 字 61 段）。
  - **维持停用（9 站，逐站换域核查证据）**：

    | 插件 | 换域核查结论 |
    |---|---|
    | `aiqu654_com` | 全家族 ReadTimeout；`aiqu226`/`asw228` 证书 SAN 指向 `dns.google`（域名已被停放）；`www.aiquxs.com` 搜索强制 302 跳 `/login.html` |
    | `yeban360_com` | 原域跳 GoDaddy 停放页；`www.wdswy.com` 的 POST `/search/` 返回 `<title>系统安全验证</title>`（图形验证码，按惯例不绕过） |
    | `0xs_net` | 主域 502；`.cc`/`.co`/`.org` 变体 ConnectError；`lingdxsw.com` SSL 错误 + 502 |
    | `69shuba_tw` | 403 `Please complete human verification`；`69shuba.cx` 301 到 `.com` 后 CF 403（简体主站由已启用的 `69shuba_com` 覆盖） |
    | `96dushu_com` | 直连与代理双路 CF 403；`m.` 与 `.net`/`.org`/`.cc` 变体 ConnectError |
    | `aishu99_com` | 全家族 ReadTimeout |
    | `quexs_org` | `301 → quexs.biz`（搜索恒返首页模板）；`.cc` 证书归属 `xs63.com`，非本站家族 |
    | `xiaoshuohu_com` | 直连 307 跳 `/WAF/VERIFY/CAPTCHA`；走代理 403 |
    | `xinjianpan_com` | `301 → jianpanxs.com`（429 + CF 检查页）；`.net`/`.cc` 不可用 |

  - **新增 2 站**：
    - `douxsw_com` 0.1.0，`https://m.douxsw.com`（抖音小说镜像）。搜索 `POST /search/`（**必须带
      `Referer: https://m.douxsw.com/`**，且连续搜索需 ≥1.2s 间隔否则返回 60 字节空壳）；详情 `/bqg/{id}/`
      内含 `div#chapterlist` 倒序预告区与第二个 `div.directoryArea` 正序目录；目录按 `select#indexselect`
      分页（每页 20 章，末个 `<option>` 文本自带区间上界，可零请求算出 `chapterCount`）；正文
      `div#chaptercontent`，同章分页靠 `a#pt_next` 的 stem 判断。实测《是谁让他重生的？！》
      `/bqg/1382082/` **544 章**，相对原唯一覆盖源 `qianyezw_com` 的 185 章有实质提升。
      **搜索间隔的真实机制是 `Set-Cookie: ss_search_delay=1`，所以 `auth.cookieDomains` 必须为空**：
      两站同属船说 CMS，搜索响应带 `ss_search_delay=1`（`Max-Age` 120 或 30 秒）。宿主的
      `CookieStore` **只存键值、不存 `Max-Age`/`Expires`**；一旦在 `metadata.yaml` 里声明
      `cookieDomains`，这个标记就被当作永久 cookie 落盘到 `backend/config/cookies/<plugin_id>.json`，
      之后每次搜索都带着它，站点永远判定「还在间隔中」——表现为搜索恒 0 命中且**不会自我恢复**。
      全仓库其余免登录三方插件都写 `cookieDomains: []`，原因就在这里。排障时除了改 metadata，
      还必须删掉已落盘的脏 cookie 文件。命中冷却时站点返回 60 字节的
      `<script>alert("搜索间隔: 120 秒")…</script>`，插件识别后直接返回空、**不重试**，
      否则重试会把窗口重置。目录与正文不受此限，订阅后阅读正常。
    - `bqg_info` 0.1.0，`https://www.bqg.info`（so-novel 规则种子 `www_bqg_info` 重写）。搜索
      `GET /search/?searchkey=<kw>`（**缺 `Referer` 服务端直接断连**）；详情 `/book/{id}/` 的
      `og:novel:*` 齐全，但 `og:image` 带重复域名 bug（`https://www.bqg.infohttps://www.bqg.info/...`），
      由 `_clean_cover()` 修正；目录内联在详情页 `dl#newlist > dd > a`（正序 785 章，上方
      `dl.panel-chapterlist` 是 12 条倒序预告需跳过），故 `chapterCount` 单页直算；正文 `div#booktxt`，
      同章分页按 `a#linkNext` 的 stem 判断。该站搜索结果以同人/续写为主、正主常垫底，`search()` 用
      `exact + fuzzy + rest` 把精确书名置顶后再 enrichment 首条。**两条水印**：明文
      `[笔趣阁信息]:bqg.info 超级好记！` 交由 `adPatterns` 单条有界规则处理；同形字水印
      （`🅑 q g.𝙄n f 𝑂` 一类，跨数学字母与圆圈字母多个区块、NFKC 无法统一）由插件内的
      Unicode 字符名折叠清除。**`proxy.mode: always`**：本机直连可访问，但远端容器直连
      `https://www.bqg.info/` 会被 `ConnectError: [Errno 104] Connection reset by peer` 直接断开，
      经代理则返回 200（首页 40,367 B、搜索页 8,958 B）。实测《庆余年》785 章，首「楔子 一块黑布」、
      末「只为心中那朵小白花写在《》结束后」。搜索间隔同样由 `ss_search_delay=1` cookie 控制
      （`Max-Age` 30 秒），因此 `auth.cookieDomains` 也清空为 `[]`；命中冷却时返回 59 字节的
      `<script>alert("搜索间隔: 30 秒")…</script>`，页面无任何结果卡片。
  - 经验补充：`bqg.info` 这类「搜索命中以同人/续写为主、正主垫底」的站点，不能靠站点排序交付，
    必须在插件内做精确书名置顶，否则用户搜正主书会拿到同人。`ttkan.cc` 则相反：同一站点
    **直连可用、代理被 CF 403**，说明 `proxy.mode` 不能按「一律 auto/always」批量套用，需逐站取证。
