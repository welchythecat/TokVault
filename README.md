# TokVault

Long-term, verifiable preservation of public TikTok posts.

Paste a TikTok URL and TokVault archives the post — video or photo carousel, audio, caption,
creator profile, and a signed, timestamped manifest — so it stays viewable even if the
original is deleted, made private, edited, or the account is banned.

**Status:** working prototype. The core archive pipeline, public API, web UI, verification,
discovery, accounts, automation scaffolding, extension and PWA have been built and exercised
against the live TikTok site. See [Known limitations](#known-limitations) for what TikTok
currently prevents, and [Not yet verified](#not-yet-verified) for what has not been run.

---

## Contents

- [What gets archived](#what-gets-archived)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Architecture](#architecture)
- [Public API](#public-api)
- [Verification](#verification)
- [Browser extension](#browser-extension)
- [PWA and share-to-archive](#pwa-and-share-to-archive)
- [Automation](#automation)
- [Operations](#operations)
- [Testing](#testing)
- [Responsible use](#responsible-use)
- [Known limitations](#known-limitations)
- [Not yet verified](#not-yet-verified)

---

## What gets archived

| Component | Detail |
|---|---|
| Video | Highest-resolution rendition, preferring a clean (non-watermarked) source; the watermarked version is the fallback. The original file is stored unmodified, plus a web-optimised H.264/AAC MP4. |
| Photo carousels | Every image at full resolution in order, the attached music track, and a rendered slideshow video (images + audio). |
| Audio | MP3, plus the sound's title, author, sound ID, whether it is an original sound, and the original creator when it is. |
| Description | The caption exactly as posted, with hashtags and @mentions parsed and linked. |
| Metadata | Post ID, original URL, post date, region, language, content labels, and engagement counts labelled "at time of archive". |
| Creator | Username, display name, user ID, avatar (downloaded, not hotlinked), bio, bio link, verified and private status, follower/following/like counts — snapshotted at every capture and keyed by permanent user ID. |
| Comments | Top comments by likes plus creator replies, when TikTok serves them to anonymous visitors. |
| Transcript | TikTok's own captions when available; otherwise Whisper, clearly labelled as machine-generated. Downloadable as TXT, SRT and VTT. |
| Edit tracking | Word-level diff of description, hashtags, mentions and labels against the previous snapshot; media changes are flagged when the file hash differs. |
| Verification | A manifest of every file's SHA-256, signed with Ed25519 and timestamped with OpenTimestamps (Bitcoin-anchored). |

---

## Quick start

### Requirements

- Docker with Compose v2
- For local development without Docker: Python 3.11+, ffmpeg and ffprobe on `PATH`, PostgreSQL 15+, Redis, an S3-compatible store, and Meilisearch.

### Run the stack

```bash
git clone <this-repo> tokvault && cd tokvault
docker compose up --build
```

Then open <http://localhost:8000>. The `web` container applies database migrations on
start; the workers wait for it to finish.

The stack starts:

| Service | Role |
|---|---|
| `web` | FastAPI application (pages, API, media delivery) |
| `worker-download` | Archive jobs — drains the manual queue before the automated one |
| `worker-transcribe` | Whisper, one job at a time |
| `worker-poll` | Watched creators, trackers, original-status checks, OpenTimestamps upgrades, stale-job reaper |
| `worker-mirror` | archive.org mirroring and storage tiering |
| `beat` | Celery scheduler |
| `postgres`, `redis`, `minio`, `meilisearch` | Datastores |

### Local development without Docker

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                              # then edit; see Configuration
alembic upgrade head
uvicorn app.main:app --reload
celery -A app.workers.celery_app worker -Q archive,archive-auto -c 2 --loglevel=info
celery -A app.workers.celery_app worker -Q transcribe -c 1 --loglevel=info
celery -A app.workers.celery_app worker -Q poll,mirror -c 2 --loglevel=info
celery -A app.workers.celery_app beat --loglevel=info
```

---

## Configuration

All settings are environment variables (see [`app/config.py`](app/config.py)). A `.env` file in
the working directory is loaded automatically.

| Variable | Default | Purpose |
|---|---|---|
| `ENVIRONMENT` | `development` | `production` enables secure cookies |
| `SECRET_KEY` | `dev-only-change-me` | Session and challenge signing. **Set a strong value in production.** |
| `BASE_URL` | `http://localhost:8000` | Used in citations and OAuth redirects |
| `DATABASE_URL` | `postgresql+psycopg://tokvault:tokvault@localhost:5432/tokvault` | PostgreSQL |
| `REDIS_URL` | `redis://localhost:6379/0` | Celery broker and rate limiting |
| `MEILI_URL`, `MEILI_MASTER_KEY` | `http://localhost:7700`, `tokvault-dev-key` | Search. If unavailable, search falls back to PostgreSQL. |
| `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | MinIO defaults | S3-compatible storage |
| `S3_BUCKET_HOT`, `S3_BUCKET_COLD` | `tokvault-hot`, `tokvault-cold` | Storage tiers |
| `COLD_AFTER_DAYS` | `90` | Media unviewed for this long moves to cold storage |
| `EXTRACTOR_USER_AGENT` | `TokVault/0.1 (+https://tokvault.example; preservation bot)` | How TokVault identifies itself to TikTok |
| `ENABLE_BROWSER_EXTRACTOR` | `true` | Allow the headless browser for sound listing |
| `FFMPEG_BIN`, `FFPROBE_BIN`, `YTDLP_BIN` | `ffmpeg`, `ffprobe`, `yt-dlp` | External tools |
| `WHISPER_MODEL`, `WHISPER_DEVICE` | `base`, `cpu` | Transcription |
| `TRANSCRIBE_INLINE` | `false` | `false` sends transcription to its own worker |
| `MAX_COMMENTS`, `MAX_COMMENT_REPLIES` | `50`, `200` | Comment capture limits |
| `RENDER_SLIDESHOW_VIDEO` | `true` | Render photo posts to video |
| `ARCHIVE_DEDUP_WINDOW_HOURS` | `24` | A requester is counted once per post per window |
| `ANONYMOUS_ARCHIVE_RATE_PER_HOUR` | `10` | Anonymous submissions per address per hour |
| `REQUIRE_POW_FOR_ANONYMOUS`, `POW_DIFFICULTY` | `true`, `16` | Proof of work for anonymous submissions |
| `API_RATE_LIMIT_PER_MINUTE` | `120` | Default API limit (API keys may override) |
| `MAX_WATCHES_PER_USER`, `WATCH_POLL_MIN_MINUTES` | `25`, `60` | Watch limits |
| `TRACKER_MAX_POSTS_PER_DAY`, `TRACKERS_OPEN_TO_USERS` | `20`, `false` | Tracker limits; admin-only by default |
| `MIRROR_ENABLED`, `MIRROR_PER_REQUEST_DEFAULT` | `false`, `true` | archive.org mirroring |
| `IA_ACCESS_KEY`, `IA_SECRET_KEY`, `IA_COLLECTION` | empty, empty, `opensource` | archive.org S3 API |
| `WAYBACK_SAVE_ENABLED` | `false` | Also submit the original URL to Save Page Now |
| `SIGNING_KEY_PATH` | `data/signing_key.pem` | Ed25519 key, generated on first use |
| `TRUST_PROXY` | `false` | Honour `X-Forwarded-For`. Enable only behind a proxy you control. |
| `ADMIN_EMAILS` | empty | Comma-separated; these accounts become administrators |
| `OAUTH_GOOGLE_CLIENT_ID` / `_SECRET`, `OAUTH_GITHUB_CLIENT_ID` / `_SECRET` | empty | Optional OAuth sign-in |

### About the object-store image

The official `minio/minio` image is no longer pullable from Docker Hub without a login, so
`docker-compose.yml` uses the API-compatible community mirror `elestio/minio`. For production,
point the `S3_*` variables at any S3-compatible service (AWS S3, Cloudflare R2, Backblaze B2,
or a MinIO release you have verified).

---

## Architecture

```
Browser / extension / PWA
        │  POST /api/archive
        ▼
  FastAPI (app/main.py) ──► ArchiveService (app/service.py)
        │                         │  creates ArchiveJob, counts the request
        │                         ▼
        │                   Celery queue "archive" (manual) / "archive-auto" (automation)
        │                         │
        │                         ▼
        │                   ArchivePipeline (app/pipeline.py)
        │                     ├─ Extractor      app/extractor/*   (page JSON → yt-dlp → browser)
        │                     ├─ MediaProcessor app/media.py      (ffmpeg)
        │                     ├─ Storage        app/storage.py    (content-addressed S3)
        │                     ├─ manifest       app/manifest.py   (Ed25519 + OpenTimestamps)
        │                     └─ PostgreSQL     app/models.py
        ▼
  Media delivery (/media/{sha256}, range requests, cold-storage restore)
```

### Design decisions worth knowing

- **Extractor abstraction.** The pipeline never talks to TikTok directly. `TikTokPageExtractor`
  reads the post data embedded in the public page; `YtDlpExtractor` is the fallback; a
  `CompositeExtractor` tries them in order. `BrowserExtractor` (headless Chromium, no login)
  is used only for sound listing. Swap in a new source by implementing `Extractor`.
- **No credentials, ever.** Only anonymous visitor cookies that TikTok itself issues are used.
  The media CDN refuses requests without them; nothing else is sent.
- **Snapshots are immutable.** A "Capture again" creates a new timestamped snapshot. A
  per-component retry repairs an existing snapshot and records the attempt in `retry_log`.
- **Graceful partial failure.** Each stage runs in its own database savepoint; a failure is
  recorded in `stages` and `missing_components` and everything else is saved.
- **Content-addressed storage.** Object keys derive from the file's SHA-256, so identical
  files across snapshots are stored once.
- **Priority by queue, not by message priority.** Manual submissions go to `archive`,
  automated captures to `archive-auto`, and workers drain the first before the second. Celery's
  Redis message-priority support silently dropped prioritised messages with the wrong
  `priority_steps`/`sep` combination; separate queues are unambiguous.

### Database

26 tables, managed by Alembic (`migrations/`). The required set — `posts`, `post_snapshots`,
`post_images`, `creators`, `creator_snapshots`, `comments`, `transcripts`, `sounds`, `hashtags`,
`media_files`, `manifests`, `users`, `collections`, `collection_items`, `watches`, `trackers`,
`archive_requests`, `archive_jobs`, `mirrors`, `takedown_requests` — plus `api_keys`,
`notifications`, `post_hashtags`, `snapshot_media`, `snapshot_creator_snapshots`,
`content_reports`.

---

## Public API

Interactive docs at `/api/docs`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/archive/challenge` | Proof-of-work challenge for anonymous submissions |
| `POST` | `/api/archive` | Submit a URL. Body: `{url, recapture?, mirror?, pow_challenge?, pow_nonce?}` |
| `GET` | `/api/job/{id}` | Job progress |
| `POST` | `/api/job/{id}/retry` | Re-run components of a job's snapshot |
| `GET` | `/api/post/{id}` | Post with its latest snapshot (`?comments=true` to include comments) |
| `GET` | `/api/post/{id}/snapshots` | Snapshot timeline |
| `GET` | `/api/user/{username}` | Creator profile, posts and profile history |
| `GET` | `/api/sound/{id}` | Sound metadata and posts |
| `GET` | `/api/collection/{id}` | Collection (public, unlisted, or own private) |
| `GET` | `/api/search` | Full-text search. Filters: `type`, `status`, `creator`, `hashtag`, `date_from`, `date_to`, `limit`, `offset` |
| `GET` | `/api/hashtag/{name}` | Posts with a hashtag |
| `GET` | `/api/signing-key` | The site's Ed25519 public key |
| `GET` | `/api/snapshot/{id}/manifest.json` | Canonical manifest |
| `GET` | `/api/snapshot/{id}/manifest.ots` | OpenTimestamps proof |
| `GET` | `/api/snapshot/{id}/verify` | Server-side check (convenience only) |

Authentication: `Authorization: Bearer tvk_…` or `X-API-Key`. Keys are created in the dashboard
and carry their own per-minute rate limit. An invalid key returns `401`; it is never silently
treated as anonymous. Anonymous submissions require a proof-of-work solution and are limited per
address.

Example:

```bash
curl -X POST https://tokvault.example/api/archive \
  -H 'Authorization: Bearer tvk_…' \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.tiktok.com/@user/video/7106594312292453675"}'
```

---

## Verification

Every snapshot has a manifest: canonical JSON (sorted keys, no insignificant whitespace)
listing the SHA-256 of every archived file plus the snapshot's metadata. The manifest is
hashed, signed with the site's Ed25519 key, and submitted to OpenTimestamps calendars, which
anchor the hash in Bitcoin.

To verify a snapshot without trusting TokVault:

1. Download `manifest.json`, `manifest.json.ots`, and the media files.
2. `sha256sum manifest.json` must equal the manifest SHA-256 shown on the page.
3. `sha256sum <file>` must equal the hash listed for that file in the manifest.
4. Verify the Ed25519 signature over the exact manifest bytes with the published public key.
5. `ots verify manifest.json.ots` checks the Bitcoin blockchain and prints the anchoring block.

A proof is `calendar` (calendars have committed to it) for a few hours, then `bitcoin` once a
block confirms it. The `upgrade_ots_proofs` task checks periodically.

---

## Browser extension

Source is in [`extension/`](extension/). Manifest V3, no dependencies.

```bash
cd extension
node build.mjs            # validates and builds dist/tokvault-extension.zip
node build.mjs --check    # validate only
```

**Load unpacked:** Chrome/Edge → `chrome://extensions` → Developer mode → Load unpacked → select
the `extension/` directory (or the zip).

Set the instance URL and an optional API key on the options page. The toolbar button archives
the post in the current tab; the right-click menu archives a linked post. With an API key the
proof of work is skipped.

---

## PWA and share-to-archive

TokVault is an installable Progressive Web App with an offline shell.

- **Android:** install from the browser, then TikTok → Share → More → TokVault. The link is
  submitted automatically through the Web Share Target API and progress is shown.
- **iOS:** Safari does not support share targets. Use the iOS Shortcut described at
  `/share-help` (it posts the shared URL to `/api/archive`), or copy the link and paste it.
- Web Share Target and service workers require HTTPS (or `localhost`).

---

## Automation

- **Watch a creator** (dashboard or creator page). The poll task checks for new posts and
  archives them into `archive-auto`.
- **Hashtag and sound trackers** (administrators by default; set `TRACKERS_OPEN_TO_USERS=true`
  to open them). Each has a sort order, a daily cap, a minimum view count and an end date.
  Tracked hashtags and sounds have pages at `/t/{hashtag}` and `/s/{soundId}`.
- **Original-status checks** run every six hours and populate the [deleted feed](/deleted).

---

## Operations

- **Storage tiering.** Media unviewed for `COLD_AFTER_DAYS` moves to the cold bucket;
  thumbnails, covers, avatars and transcripts always stay hot. Cold files are restored on
  demand when requested.
- **Admin dashboard** (`/admin`): archive volume, failure rates by stage with spike alerts,
  storage by tier, queue depth and processing time, top requested posts, most watched creators,
  active trackers, the takedown queue, failed jobs, and mirrors needing archive.org follow-up.
- **Stale jobs.** A job whose enqueue failed is re-enqueued by `reap_stale_jobs`; one that
  stopped reporting progress is marked failed.
- **Mirroring.** When enabled, each snapshot (media, metadata JSON, manifest, proof) is uploaded
  to archive.org and the original URL is submitted to Save Page Now. Takedowns flag mirrors for
  follow-up.

---

## Testing

```bash
pytest                      # everything (includes one test that contacts the OTS calendars)
pytest -m "not network"     # no network
```

310 tests cover URL parsing and short-link resolution, metadata extraction from real captured
TikTok payloads, slideshow handling, diff generation, manifest and timestamp creation, the
archive pipeline (partial failures, retries, edit tracking, de-duplication), the archive
service (request counting, rate limits), and the HTTP API and pages.

Unit tests use in-memory SQLite with fake extractors and object stores, so they need no
services.

---

## Responsible use

- Only publicly accessible content is archived. TokVault never uses accounts or credentials.
- `/takedown` accepts DMCA, privacy and comment-removal requests; an administrator reviews
  them. Removals can hide a whole post, a single snapshot, or individual comments.
- `/report` lets any visitor flag an archived post as illegal or harmful (illegal content,
  CSAM, non-consensual imagery, harassment, self-harm, spam). Reports are anonymous by
  default and never remove content on their own; they appear in the admin queue, where an
  administrator can hide the post or dismiss the report. Reports of illegal content and
  CSAM are surfaced first, with links to NCMEC's CyberTipline and the INHOPE hotlines.
- Terms of Service and Privacy Policy are at `/terms` and `/privacy`.
- The extractor identifies itself honestly. Respect TikTok's terms and robots policy, keep
  polling intervals conservative, and do not use TokVault to republish private information.

---

## Known limitations

These were confirmed against the live site in December 2026 and are properties of TikTok, not
choices made here.

- **Comments are behind a login wall.** TikTok returns an empty body to anonymous callers and
  shows a login dialog over the comment panel. Since TokVault never uses credentials, comments
  are recorded as "unavailable" with the reason and the total count at capture time. The
  comment pipeline is implemented and tested; it will capture comments if TikTok serves them.
- **Creator post lists are not available anonymously.** The profile grid fails even in a real
  browser. "Watch a creator" therefore often cannot discover new posts automatically; the watch
  records when it last checked and why nothing was found.
- **Hashtag post lists are empty anonymously.** Hashtag trackers are affected in the same way.
  Sound pages do work (through the headless browser).
- **Photo pages are only server-rendered on the `/video/` path.** `/photo/ID` URLs are
  normalised to `/video/ID` for fetching; the post type comes from the payload.
- **Whisper needs speech.** Music-only posts transcribe to nothing; this is recorded as "no
  speech detected".
- **The extension and PWA share target need HTTPS** or `localhost`.

---

## Not yet verified

- **Bitcoin confirmation of OpenTimestamps proofs.** Proofs were created and verified as
  `calendar` (pending). The upgrade path to `bitcoin` is implemented and tested for parsing, but
  no proof in this environment has been observed reaching a confirmed block.
- **archive.org mirroring.** Implemented; not run, because it needs archive.org credentials.
- **OAuth sign-in.** Implemented; not run, because it needs provider credentials.
- **Email notifications.** Not implemented; in-app notifications are stored but no mail is sent.
- **The full Docker Compose stack.** The datastores, the web app and the archive worker were run
  and exercised; `worker-transcribe` was run and transcribed an archived post (correctly
  reporting "no speech detected" for a music-only clip); `worker-poll`, `worker-mirror` and
  `beat` were started but their scheduled work was not observed end to end.
- **Saving a Whisper transcript of real speech.** Whisper itself was verified on a speech
  sample, and the worker's save step is covered by unit tests, but the two were not combined
  against the live database.
- **The `content_reports` migration against PostgreSQL.** The report feature is covered by
  tests on SQLite, but the Alembic migration that creates the table has not been applied to a
  PostgreSQL database (the command was blocked by the permission system). Run
  `alembic upgrade head` and confirm it succeeds.
- **Real iOS/Android share-sheet behaviour.** The endpoints are implemented and tested; the
  on-device flow was not exercised.
