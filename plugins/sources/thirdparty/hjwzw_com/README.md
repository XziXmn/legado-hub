# 黄金屋中文

- Plugin ID: `hjwzw_com`
- Domain: `tw.hjwzw.com`
- Base URL: `https://tw.hjwzw.com`
- Auth: none
- Content: free

插件使用站点的搜索页、OpenGraph 详情字段、完整目录页和章节正文页。站点输出繁体中文，所有面向阅读端的文本均由宿主转换为简体中文。

`0.1.1` 修复正文完成简繁转换后段落换行被压平的问题。

## Fixture Smoke

```powershell
cd backend
python scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/hjwzw_com
python -m app.source_plugins.smoke ../plugins/sources/thirdparty/hjwzw_com --keyword "剑宗外门"
```

## 2026-12-05 修复记录

2026-12-05 修复：搜索页模板改版，原 `span.wd10 a[href^="/Book/"]` / `span.wd7` / `span.wd9` 全部 0 命中。已重写 `_parse_search` 同时支持两种形态：精确命中时服务端直接返回详情页（读 `og:novel:*`），模糊命中时解析 `div.list-book` 卡片；作者交由 `enrich_search_items_from_detail` 补全。实网体检 `search=1 toc=713 chars=3701`。
