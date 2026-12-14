# 速读谷

- Plugin ID: `sudugu_org`
- Primary: `https://www.sudugu520.com`
- Mirror: `https://www.suduguu.com`
- Backup: `https://www.sudugu.cc`
- Source seed: so-novel `sudugu.org`
- Auth: none
- Content: free
- Version: `0.1.8`（2026-12-14）

## 站点关系

三个活站共用一套模板家族，但**书号不互通**，所以不能用一条"旧域改写"规则覆盖全部：

| 站点 | 角色 | 《凡人修仙传》书号 | 说明 |
| --- | --- | --- | --- |
| `www.sudugu520.com` | 主站 | `/104/` | 主链路：搜索、详情、目录、正文 |
| `www.suduguu.com` | 镜像 | `/128/` | 同模板、独立书号；主站搜索失败时回退 |
| `www.sudugu.cc` | 备用站 | `/191/` | 另一套搜索模板、独立书号；仅作搜索备用 |
| `www.sudugu.org` | 旧域 | — | 301 → `https://www.sudugu520.com`，**丢弃 path/query** |
| `www.sudugu.co` | 旧域 | — | 301 → `https://www.sudugu.cc`，**保留 path/query** |

旧域映射是显式表（`_LEGACY_HOST_MAP`）：`.org → 520`、`.co → cc`。`sudugu.cc` 与 `suduguu.com` **不在映射表内**——把它们改写到 `sudugu520.com` 会把 `/191/` 解析成完全无关的另一本书。

## 2026-12-14（0.1.8）修复记录

- **修复串书 Bug**：0.1.7 的 `_LEGACY_HOSTS` 把 `sudugu.cc` 也改写到 `sudugu520.com`，导致存量 `.cc` 书链（如 `/191/`）会打开另一本无关小说，搜索备用结果也会被改写。现在改为按站点精确映射。
- **搜索**：主站 → `suduguu.com` 镜像 → `sudugu.cc` 备用；先查简体关键词再查原词；`page > 1` 直接返回空（站点无分页参数）。
- **`_search_backup` 重写**：`.cc` 已无 `.bookbox` 模板，改为复用通用 `div.item` 解析器，并支持"精确书名 302 到详情页"的 `.item h1 > a` 分支。
- **`_parse_search_items`**：主站搜索卡片的第一个 `<p>` 是状态行（`已完结 仙侠`），只把显式 `简介：` 行当简介，其余交给 `detail()` 补全，避免用状态文本污染 `intro`。
- **目录**：只跟随 `#pages a.gr` / `.pages a.gr` 中文本为 `下一页` 的链接；末页的"下一页"是无 `href` 的 `<span>`，据此自然终止。
- **正文**：只跟随 `.prenext a` 中文本为 `下一页` 且与当前章 `stem` 相同的链接（`_chapter_stem` 兼容 `-2` / `_3` 两种分页写法）；空壳页仍按章号 +1 回退，回退命中后继续沿回退页自己的分页链走。
- **正文净化**：新增 `（本章完）` 标记与短行垃圾词（`速读谷` / `sudugu` / `最新网址` / `请记住本站` / `加入书签` / `返回目录` / `手机阅读` / `txt下载`，仅作用于 ≤40 字的行）；正文容器 `.con` / `#content` 永不被广告块规则整块删除。

## 实网复核（2026-12-14）

- 搜索 `凡人修仙传` → 1 条，`bookUrl = https://www.sudugu520.com/104/`
- 详情 → `凡人修仙传` / `忘语` / `724.9万字`
- 目录 → 999 + 999 + 530 = **2528 章**，URL 唯一、index 连续
- 正文 `第一章 山边小村` → 4 页合并 **2491 字 / 37 段**

## Fixture Smoke

Fixtures cover `search`, `detail`, `toc` (3 pages), and `chapter` (4 pages) under `smoke/fixtures/`.
Fixture keys use the **bare URL** because `FixtureFetcher` ignores `params`.

```powershell
cd backend
python scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/sudugu_org
python -m app.source_plugins.smoke ../plugins/sources/thirdparty/sudugu_org
```
