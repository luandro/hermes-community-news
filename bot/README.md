# Community News Bot — M4 (weekly recap, purge, cron)

A small, stdlib-first Python package that fetches community RSS feeds, filters
and deduplicates articles, scores them against your themes, downloads full
article bodies, translates and simplifies them for accessibility, and posts a
daily top-5 plus a weekly recap to Telegram. Old payloads are purged from disk
after 30 days while their metadata rows stay in SQLite.

## Requirements

- Python 3.14 (3.11+ should work)
- `feedparser`, `httpx`, `pyyaml`, `pytest`, `trafilatura`, `playwright`,
  `edge-tts`
- `ffmpeg` (optional but recommended: TTS keeps MP3 when it is missing)

```bash
uv pip install --python "$(command -v python3)" feedparser httpx pyyaml pytest trafilatura playwright edge-tts
# with this repo's venv:
.venv/bin/python -m playwright install chromium
# or, on a normal system Python:
# uv pip install --system feedparser httpx pyyaml pytest trafilatura playwright edge-tts
# python -m playwright install chromium
```

`ffmpeg` converts the edge-tts MP3 to small OGG/Opus files. Check it with
`which ffmpeg`; if missing, `lib/tts.py` keeps the MP3 and logs once.

## Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | to send | Bot token from @BotFather |
| `CN_CHANNEL_ID` | to send | Target chat/channel id (e.g. `-1001234567890`) |
| `ZAI_API_KEY` | for LLM steps | Bearer token for Z.AI (region classifier, dedup judge, Z.AI embedding fallback) |
| `CN_USER_AGENT` | no | Overrides the browser User-Agent sent to feeds and article pages |
| `CN_LLM_MODEL` | no | Default `glm-5.3-flash` |
| `CN_VISION_MODEL` | no | Vision model for image captions, default `glm-4.6v` |
| `CN_TTS_VOICE` | no | edge-tts voice, default `pt-BR-FranciscaNeural` |
| `CN_MAX_PER_RUN` | no | Accessibility budget per run, default 15 |
| `CN_EMBED_PROVIDER` | no | Embedding chain: `auto` (default), `ollama`, or `zai` |
| `CN_EMBED_MODEL` | no | Ollama default `nomic-embed-text`; Z.AI fallback default `embedding-3` |
| `OLLAMA_URL` | no | Ollama base URL, default `http://localhost:11434` |
| `ZAI_BASE_URL` | no | Default `https://api.z.ai/api/coding/paas/v4` |
| `CN_DB_PATH` | no | Override `db/news.sqlite` (tests/demos) |
| `CN_SOURCES_YAML` | no | Override `config/sources.yaml` |
| `CN_THEMES_YAML` | no | Override `config/themes.yaml` |

Keys are read **only** from the environment; nothing is hardcoded. `--dry-run`
does not need `TELEGRAM_BOT_TOKEN` or `CN_CHANNEL_ID`.

Embeddings try providers in order, first working one wins (logged once per run):
local Ollama (`OLLAMA_URL/api/embed`, model from `CN_EMBED_MODEL`, default
`nomic-embed-text`, 768 dims), then Z.AI (`ZAI_API_KEY`; an `Unknown Model`
reply, code 1211, is skipped without a retry), then normalized-title
similarity. Set `CN_EMBED_PROVIDER=ollama` or `zai` to pin one provider;
`auto` (the default) keeps the full chain.

## Configure

- `config/sources.yaml` — feeds. `rank` is **1–5 where 5 is most trusted**;
  the score uses `rank / 5`. Set `type: js` for sites that need a headless
  browser; the default `rss`/`html` path uses httpx.
- `config/themes.yaml` — 3 example themes with `weight` and `keywords`.
  Keyword matching is accent/case-insensitive over title + summary.

Both files carry a header comment documenting their schema. Re-running the
seed upserts name/rank/weight/keywords but preserves runtime state (`etag`,
`last_modified`, `fail_streak`, `feedback_mult`).

## Run order

```bash
# 1. Seed sources + themes (fetch.py also seeds automatically)
python -m lib.config

# 2. Fetch RSS (one failing source never stops the others)
python bin/fetch.py

# 3. Prefilter -> dedup -> score -> shortlist (top 15)
python bin/process.py

# 4. Download full bodies + classify Amazon region + cache image URLs
python bin/download.py

# 5. Accessibility: translate, simplify, caption, TTS (shortlisted only)
python bin/accessibility.py --limit 2

# 6. Preview the daily top-5 without sending
python bin/post_daily.py --dry-run

# 7. Send for real (claims the period first, so it cannot double-post)
python bin/post_daily.py

# 8. Preview the weekly recap (Friday 18:00 anchor, one message)
python bin/post_weekly.py --dry-run

# 9. Purge article payloads: rows kept, text/audio files older than 30d deleted
python bin/purge.py --dry-run
python bin/purge.py
```

Pipeline order: **fetch → process → download → accessibility → post daily →
post weekly → purge**.  `bin/recompute_weights.py` runs nightly after the
reaction poller, and `bin/purge.py` runs nightly after the posts.

### Demo without live feeds

`config/sources.demo.yaml` points at local RSS fixtures, so the whole pipeline
can run offline:

```bash
export CN_DB_PATH=db/demo.sqlite
export CN_SOURCES_YAML=config/sources.demo.yaml
python -m lib.config
python bin/fetch.py --now window-mid
python bin/process.py
python bin/post_daily.py --dry-run
```

`file://` feed URLs are supported by `bin/fetch.py` for exactly this purpose,
and `--now window-mid` stamps the demo articles inside the current daily
window so the dry-run has something to show at any time of day.

## How the pipeline works

1. **Prefilter** — an article survives only if a theme keyword appears in
   title + summary; otherwise `stage='filtered'`.
2. **Dedup** — each candidate is compared with articles from the last 72 h
   (any source). When both sides have an embedding (`lib/embed.py`, cached in
   `articles.embedding`), cosine similarity decides: `>= 0.88` is a duplicate,
   `0.75–0.88` asks the flash model for `{"same_story": bool}` (on any LLM
   error the cut is `similarity >= 0.82`), and below `0.75` the normalized-title
   path runs. Missing embeddings — or every embedding provider failing (Ollama
   down and Z.AI unable to serve) — use the title path too: `difflib`
   similarity `>= 0.9`. The highest-rank
   article is kept as `deduped`; duplicates become `filtered` and share its
   `cluster_id`. Vectors are embedded in batches of 32 and never recomputed.
3. **Score** —

   ```text
   score = (rank/5) * theme_w * best_theme_match * (1 + 0.5*region)
           * src_mult * theme_mult * recency
   recency = exp(-age_h / 36)
   ```

   `region = region_amazon` (1 for Amazon items, else 0), so an Amazon-tagged
   article gets a `1.5x` boost. The best theme (and all keyword matches) are
   stored in `article_themes`.
4. **Shortlist** — the top 15 `deduped` articles by score move to
   `stage='shortlisted'`.
5. **Download** — `bin/download.py` fetches full bodies for `deduped`,
   `shortlisted` and `processed` articles that have no `body` yet. `rss`/`html`
   sources use httpx + trafilatura; `js` sources share one headless Chromium
   instance per batch. It also caches up to three likely-large image URLs
   (`articles.images`) for the caption stage. Failures set `stage='failed'`
   and bump the source's `fail_streak`; one bad URL never stops the batch. The
   same stage caches `body_lang` (Portuguese stopword heuristic) and runs the
   region classifier, storing `region_amazon` / `region_conf`.
6. **Accessibility** — `bin/accessibility.py` only looks at
   `stage='shortlisted'` articles without `summary_pt`. It translates the title
   (unless it already looks Portuguese) and non-Portuguese bodies, writes a
   3–6 sentence plain-Portuguese summary, captions up to three images with the
   vision model, and synthesizes `data/audio/{id}_full.ogg` and
   `{id}_summary.ogg` with edge-tts (`lib/tts.py`, chunked at ~3000 chars).
   `summary_pt` plus `audio_summary` moves the article to `stage='processed'`.
   `CN_MAX_PER_RUN` (default 15) and `--limit N` cap each run; without
   `ZAI_API_KEY` the whole stage exits after one log line.
7. **Daily post** — picks up to 5 shortlisted articles whose `first_seen_at`
   falls in `[yesterday 18:00, today 18:00]` America/Sao_Paulo, capped at
   2 per source and 3 per theme. When `summary_pt` exists the message shows
   `title_pt`, the first two summary sentences, source · theme · score.
   A `posts` row (`status='sending'`) is inserted before the first message;
   `UNIQUE(kind, period)` makes a second run a silent no-op. Each item is sent
   separately with a 1 s gap, then the row becomes `sent` with the last
   `message_id`.
8. **Weekly recap** — `bin/post_weekly.py` takes up to 10 `processed` articles
   from the last seven days by score, capped at 3 per source and 4 per theme,
   and sends **one** message: `📰 Resumo da semana (dd/mm–dd/mm)` with numbered
   `title_pt` + first `summary_pt` sentence + source · theme. Summaries are
   trimmed so the whole message stays under Telegram's 4096-character limit.
   The claim is `posts(kind='weekly', period='YYYY-Www')` (ISO week). A failed
   send deletes its claim row so the next run can retry; fewer than three
   items still posts what exists, and zero items logs
   `weekly: nothing to send`.
9. **Purge** — `bin/purge.py` keeps every article row but clears the payload
   once the article is older than 30 days: `has_full=0`, `body`, `body_pt`,
   `audio_full`, `audio_summary` and `image_captions` become `NULL`, and
   `purged_at` is stamped. Matching files under `data/audio`, `data/raw` and
   `data/text` are deleted only when their **mtime is also older than 30
   days**; nothing younger is ever removed. `--dry-run` lists the files it
   would delete and prints one count per directory.

### Amazon-region classifier

`lib/region.py` checks keyword hints first (Legal-Amazon state codes, cities
such as Manaus/Belém/Porto Velho, and biome terms such as *floresta
amazônica*); a hit returns `(1, 0.9)` with no LLM call. Otherwise, for text
longer than 200 characters and with `ZAI_API_KEY` set, it asks the LLM for
`{"amazon_region": 0|1, "confidence": float}`. Short items and no-key runs
return `(0, 0.5)`; the no-key warning is logged once.

## Database

SQLite at `db/news.sqlite`, WAL mode. Tables: `sources`, `themes`, `articles`,
`article_themes`, `posts`; indexes on `articles(stage)` and
`articles(first_seen_at)`. The schema lives in `lib/db.py`; `ensure_schema`
also ALTERs older databases to add `articles.body`, `body_lang`,
`downloaded_at`, `embedding`, plus the M2 accessibility columns
(`title_pt`, `body_pt`, `summary_pt`, `image_captions`, `images`,
`audio_full`, `audio_summary`, `processed_at`).

## Cron

All jobs run through the `community-news` profile CLI with `--no-agent`,
`--deliver local`, `--failure-deliver local`, `--catch-up off` and
`America/Sao_Paulo`.  The shell wrappers live in
`~/.hermes/profiles/community-news/scripts/`; each one sources the profile
`.env`, `cd`s to this repo and execs `.venv/bin/python`.

```bash
community-news cron list
community-news cron create "5 18 * * 5" --name cn-weekly \
  --script cn-weekly.sh --no-agent --deliver local \
  --failure-deliver local --catch-up off \
  --timezone America/Sao_Paulo
```

| Job | Schedule (SP) | Wrapper → script | State |
| --- | --- | --- | --- |
| `cn-fetch` | `0 */4 * * *` | `cn-fetch.sh` → `bin/fetch.py` | active |
| `cn-process` | `0 7,16 * * *` | `cn-process.sh` → `bin/process.py` | active |
| `cn-daily-post` | `0 18 * * *` | `cn-post-daily.sh` → `bin/post_daily.py` | active |
| `cn-purge` | `30 3 * * *` | `cn-purge.sh` → `bin/purge.py` | active |
| `cn-weights` | `0 3 * * *` | `cn-weights.sh` → `bin/recompute_weights.py` | active |
| `cn-accessibility` | `30 16 * * *` | `cn-accessibility.sh` → `bin/accessibility.py` | active |
| `cn-weekly` | `5 18 * * 5` | `cn-weekly.sh` → `bin/post_weekly.py` | active |
| `cn-dm` | `*/30 * * * *` | `cn-dm.sh` (`CN_DM_POLL=1`) → `bin/serve_dm.py` | **paused** |
| `cn-reactions` | `*/30 * * * *` | `cn-reactions.sh` (`CN_REACTIONS_POLL=1`) → `bin/poll_reactions.py` | **paused** |

`cn-dm` and `cn-reactions` stay paused because the Hermes gateway owns the
Bot API `getUpdates` loop; enabling a second poller would fight it for updates.
Resume them only after the gateway reaction hook is wired up in go-live.

Run `post_daily` a few minutes after 18:00 so the window has closed, and
`post_weekly` a few minutes after Friday 18:00.  Claim rows mean a retry after
a successful send is harmless.

## Go-live checklist

1. Replace the example feeds and themes with your own:
   `config/sources.yaml` and `config/themes.yaml` (keep the schema comments).
2. Seed the DB: `.venv/bin/python -m lib.config`.
3. Run the pipeline once end to end:
   `.venv/bin/python bin/fetch.py && .venv/bin/python bin/process.py && .venv/bin/python bin/download.py`
   then `.venv/bin/python bin/accessibility.py --limit 2`.
4. Point `TELEGRAM_BOT_TOKEN` + `CN_CHANNEL_ID` in the profile `.env` at a
   **test channel** and verify the posts:
   `.venv/bin/python bin/post_daily.py --dry-run` and
   `.venv/bin/python bin/post_weekly.py --dry-run`, then send for real.
5. Confirm `community-news cron list` shows nine jobs; `cn-weekly`,
   `cn-accessibility` and `cn-weights` must be active.
6. Wire the gateway reaction hook, then resume the two paused pollers with
   their ids from `community-news cron list`:
   `community-news cron resume 3dd10fbefe85` (cn-dm) and
   `community-news cron resume 7d792e65b576` (cn-reactions).
7. Switch `CN_CHANNEL_ID` to the public channel and let the cron take over.

## Tests

```bash
python -m pytest tests/ -q
```

Tests use `tmp_path` databases and never touch the network (httpx, playwright,
the LLM client, vision calls and edge-tts are faked). Covered: schema + UNIQUE
constraints + column migration, dedup similarity and embedding thresholds/judge/
cache, score formula (including the `1 + 0.5*region` boost), region hints/LLM/
no-key paths, download stage transitions + image-URL caching, translation and
summary chunking/prompt contracts, vision no-key/request shape, TTS chunking +
ffmpeg fallbacks, accessibility end-to-end, daily and weekly diversity caps,
weekly window/formatting/4096-char trimming, summary-aware message formatting,
post-claim idempotency and weekly failed-claim retry, plus purge file matching,
the 30-day mtime guard and dry-run behaviour.

## Files

```text
lib/db.py          schema, connection, WAL, idempotent column migrations
lib/config.py      YAML loader + DB seeding
lib/llm.py         Z.AI chat client with JSON-schema retry
lib/embed.py       embedding chain (Ollama -> Z.AI), float32 BLOB helpers
lib/extract.py     httpx/playwright download + trafilatura + language + image URLs
lib/region.py      Amazon-region hints + LLM fallback
lib/vision.py      optional Z.AI image captions for blind readers
lib/tts.py         edge-tts synthesis, chunking + ffmpeg OGG/Opus conversion
lib/telegram.py    Bot API sendMessage + 4096-char chunking
lib/textutil.py    normalisation, similarity, keyword matching
lib/scoring.py     score formula
lib/select.py      daily window, diversity selection, post claim
bin/fetch.py       RSS fetch with conditional GET + per-source errors
bin/process.py     prefilter -> dedup -> score -> shortlist
bin/download.py    full-body download + region classification + image URLs
bin/accessibility.py translate + simplify + captions + audio for shortlisted
bin/post_daily.py  idempotent daily digest
bin/post_weekly.py idempotent one-message weekly recap (ISO-week claim)
bin/recompute_weights.py nightly source/theme feedback multipliers
bin/poll_reactions.py opt-in one-pass reaction poller (CN_REACTIONS_POLL)
bin/serve_dm.py    opt-in one-pass DM handler (CN_DM_POLL)
bin/purge.py       row payload purge + 30-day file deletion
config/*.yaml      templates (+ sources.demo.yaml for offline demos)
tests/             pytest suite and demo feeds
```

## Current limitations

- Translation and summaries use the same Z.AI chat model; without
  `ZAI_API_KEY` the accessibility stage is skipped (no partial output).
- Audio keeps MP3 when `ffmpeg` is missing.
- `region_amazon` / `region_conf` are cached by `bin/download.py`; process only
  consumes them. Without `ZAI_API_KEY` the LLM fallback is disabled and only
  keyword hints can tag Amazon items.
- Purge matches files by stored audio paths, `url_hash`, or an id token in the
  filename. A file renamed beyond recognition would be left on disk.
- The weekly claim is per ISO week; a failed send deletes its row, so retrying
  within the same week works. A successful send cannot be repeated that week.
- `cn-dm` and `cn-reactions` must stay paused until the gateway owns reaction
  and DM updates through its hook.
