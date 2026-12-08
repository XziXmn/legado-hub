# 全本小说网

- Plugin ID: `quanben5_com`
- Domain: `quanben5.com`
- Base URL: `https://www.quanben5.com`
- Source seed: so-novel `quanben5.com`
- Auth: none
- Content: free

现场补充：

- 该源更偏向完本书搜索，实时搜索失败时会回落到 explore 并保留 trace。
- 搜索结果会做同源详情补字段，避免回落时只剩书名和 URL。

## Fixture Smoke

Fixtures cover `search`, `detail`, `toc`, and `chapter` under `smoke/fixtures/`.

```powershell
cd backend
python scripts/validate_source_plugin.py --plugin ../plugins/sources/thirdparty/quanben5_com
```

## 2026-12-05 修复记录

2026-12-05 修复：链路本身可用（toc 2453），但 `search()` 对所有命中都做详情 enrichment，每个都拉 337KB 目录页，越过 20s 超时。已改成只对 `exact or items[:3]` 做 enrichment。实网体检 `search=1 toc=2453 chars=11970 6705ms`。
