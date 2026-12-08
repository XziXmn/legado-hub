# 速读谷

- Plugin ID: `sudugu_org`
- Domain: `sudugu.org`
- Base URL: `https://www.sudugu.org`
- Backup URL: `https://www.sudugu.co`
- Source seed: so-novel `sudugu.org`
- Auth: none
- Content: free

现场补充：

- `.org` 保持主链路；仅当主站搜索无结果或失败时，才使用 `.co` 的独立搜索协议发现备用书籍 URL。
- 搜索失败时会保留 trace，并对返回项做同源详情补字段。
- 作者字段已清理 `作者：` 前缀；2026-07-28 真实闭环通过，目录 2512 章。
- 目录分页按真实下一页终止，不再使用固定页数上限。
- 2026-07-31 复核：`.org` 搜索、详情、分页目录和正文均可用；`.co` 搜索、详情、目录可用，但部分旧书正文为空，因此不替代主链路。

## Fixture Smoke

Fixtures cover `search`, `detail`, `toc`, and `chapter` under `smoke/fixtures/`.

```powershell
cd backend
python scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/sudugu_org
```

## 2026-12-05 修复记录

2026-12-05 修复：`www.sudugu.org` / `www.sudugu.co` 现在是**裸域 301**（`Location: https://www.sudugu520.com`，路径被丢弃），旧 `base_url` 拼出的 `/697/`、`/i/sor.aspx?key=` 全部落到首页 HTML，因此目录恒为空。已把 `base_url`/`backup_url` 迁到 `sudugu520.com`/`sudugu.cc`，新增 `_normalize_url()` 把历史链接里的旧域统一改写（保留 path/query），正文首行重复标题已剔除。实网体检 `search=1 toc=2528 chars=2491`。
