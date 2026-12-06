# Google News RSS fallback for RSS-less sources

## Feed
`https://news.google.com/rss/search?q=site:<domain>&hl=pt-BR&gl=BR&ceid=BR:pt-419`

Standard RSS. Every item `<link>` is `https://news.google.com/rss/articles/<id>?oc=5` where `<id>` is urlsafe-base64 (add `=` padding). Decoding the id gives protobuf bytes whose embedded string starts `AU_yq...` — it is NOT a URL; never try to decode it directly.

## Link resolution (batchexecute method)
1. GET the google news article page with a browser UA. The HTML contains `data-n-a-id="<id>"` and `data-n-a-sg="<signature>"` (plus `data-n-a-ts` timestamp).
2. POST `https://news.google.com/_/DotsSplashUi/data/batchexecute` with an `f.req` payload of the shape
   `[["Fbv4je","[\\"garturlreq\\",[[...locale array...],\\"X\\",\\"X\\",1,[1,1,1],1,1,null,0,0,null,0],\\"<id>\\",<ts>,\\"<sig>\\"]",null,"generic"]]`
   — build it in Python with json.dumps, not string templates.
3. The first response chunk contains `garturlres` followed by the real article URL. Regex-extract the `https://...` after it.

The response shape changes without notice — the ONLY acceptance gate is resolving ≥2 real article URLs in a live run. Budget 15s connect / 30s read, 2 retries, return None on any failure.

## Pipeline integration rules
- Cache resolutions in a `gnews_links(gnews_id PRIMARY KEY, url, resolved_at)` table — never resolve the same link twice.
- Insert articles with the RESOLVED url only; skip (log) items whose resolution fails. Storing google.com URLs breaks dedup, download, and purge.
- Strip the " - <Publisher>" suffix Google appends to titles — DM title matching keys off titles.
- Publisher sites behind Cloudflare/Mod_Security may still 403 article downloads even when the feed worked. Accept title-only articles; never let download failures increment the source's fail_streak, or one bad batch auto-disables the source.
