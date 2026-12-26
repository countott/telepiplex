# Telepiplex

**Search, download to 115, and organize your media from Telegram.**

[简体中文](README.md) · [Quick start](#quick-start) · [Everyday use](#everyday-use) · [Features](#feature-modules) · [MIT License](LICENSE)

Send your Telegram bot a title or a link to a movie or show. Choose a release and a destination, then confirm the download. Telepiplex shows progress as it downloads to 115 and organizes your files. You can also organize existing files, find subtitles, or request a Plex library scan.

Self-host Telepiplex in a single Docker container. Install and update individual modules from Telegram.

```mermaid
flowchart LR
    A[Title or media page link] --> B[Confirm work and episode range]
    B --> C[Choose release and destination]
    C --> D[115 offline download]
    D --> S[Find external subtitles with the optional caption module]
    S --> E[Identify and organize files]
    E --> F[Report organization results]
    G[Existing files on 115] --> E
    H[Manually request Plex scan] --> I[Plex library]
```

The automatic task ends with file organization. Plex scans are initiated separately and require your existing media access or mounting setup.

## What it does

- **Confirm the work before finding a release.** Wikipedia and Wikidata discover works; TVDB, TMDB, Douban, and AniList enrich confirmed records within their respective roles. You choose between ambiguous matches. Search does not require AI.
- **Search for a movie, full series, season, pack of aired episodes, or single episode.** Query your Prowlarr indexers, validate identity, year, and episode scope, then deduplicate and rank releases. Each resolution tab (2160p, 1080p, or Other) shows up to eight top-ranked releases grouped by source.
- **Download to 115 and track progress.** Authorize through a QR code or Access/Refresh Tokens, choose a destination, and follow download status with automatic token refresh.
- **Organize actual files.** Identify movies, episodes, and external subtitles individually, and generate consistent paths and filenames. Files without a reliable mapping stay in place; destination conflicts are reported separately.
- **Manage modules in Telegram.** Install, configure, update, enable, disable, and roll back Features. Routine Feature updates do not require restarting the Host container.
- **Keep useful task records.** Each stage reuses its own status message, rejects stale buttons and duplicate submissions, and produces readable logs alongside structured diagnostics.

## Feature modules

| Feature | Purpose | Dependencies | Details |
| --- | --- | --- | --- |
| `download` | 115 authorization, offline downloads, and storage access | None | [Module guide](features/download/README.md) |
| `search` | Media confirmation, metadata enrichment, and release search | `download` | [Module guide](features/search/README.md) |
| `rename` | Organize downloads and existing media on 115 | `download`, `search` | [Module guide](features/rename/README.md) |
| `sync` | Manually manage Plex scans and metadata enhancements | None | [Module guide](features/sync/README.md) |
| `caption` | Chinese external subtitles after download, from a library, or by query | `download`, `search`, `rename` | [Module guide](features/caption/README.md) |

Host 3.19.0 supports old and new Features together. Search 2.23.0 requires Host API 1.12. Download 2.12.0 and Rename 2.14.0 still support Host API 1.11. All three packages bundle SDK 2.9.0.

For the complete search and organization flow, install `download → search → rename` in that order. Install `sync` as needed. Install `caption` after Rename to add external subtitle lookup before organization, library selection through `/caption` or `/caption scan`, and standalone `/caption Title Year` queries.

## Quick start

### 1. Prepare the environment

Use a server with Docker Compose. The official image currently targets **Linux / amd64**.

Have a Telegram Bot Token, your numeric Telegram user ID, and valid 115 authorization ready. Release search also needs a Prowlarr instance with configured indexers. The container must be able to reach Telegram, 115, and your enabled metadata services.

Download and extract the repository ZIP. From the extracted directory, prepare the configuration:

```bash
mkdir -p data
cp config/config.yaml.example data/config.yaml
```

Edit `data/config.yaml` and replace at least `bot_token` and `allowed_user`. `allowed_user` is a numeric user ID, not a username; the current access configuration allows one user.

```yaml
log_level: info
bot_token: "your_bot_token"
allowed_user: 123456789
plugins:
  root: /config/plugins
  catalog: https://raw.githubusercontent.com/countott/telepiplex/catalog/catalog.yaml
  catalog_refresh_interval: 21600
```

All user configuration lives in `/config/config.yaml`. The [complete template](config/config.yaml.example) separates Bot/logging, the `plugins` runtime, `shared` category routes and TMDB credentials, and per-Feature settings under `features`.

### 2. Start the container

Edit [docker-compose.yaml](docker-compose.yaml). Replace the placeholder mount `/to/your/path/config:/config` with the directory you just prepared:

```yaml
volumes:
  - ./data:/config
```

Then run:

```bash
docker compose up -d
docker logs -f telepiplex
```

The default image is `ghcr.io/countott/telepiplex:latest`. The Bot receives messages through polling, so the default Compose setup does not expose ports. On Unraid, use the same image and map a persistent directory to `/config` inside the container.

The active Host configuration is `/config/config.yaml` inside the container. Prowlarr and Plex addresses must be reachable from the container; `127.0.0.1` inside it refers to the container itself.

### 3. Install and configure modules

Open your Bot in Telegram and send `/start`. Send `/plugin` to open module management.

Install `download` first, then `search` to find releases and download them to 115. Add `rename` to organize files automatically. The Install button appears once all required modules are available. If a dependency is missing, install the module listed next to it first. Install and Update use the latest stable version compatible with your Host. Telepiplex never installs automatically.

You can fill in the main configuration before installing modules. You can also send `/config` to edit shared or module settings and confirm changes to the same file.

Upgrade Host to 3.19.0 first. Host opens ordinary settings for Download, Search, Rename and Caption directly. The shortcuts `/search_config`, `/rename_config` and `/caption_config` open the same panels. Download handles 115 authorization. Sync keeps its existing configuration flow.

Edit several fields within an ordinary settings group. The panel marks pending fields and previews the changes with sensitive values hidden. Select a field again to revise or undo it. Confirm once to validate and save the group. Cancel all changes or send `/q` to discard them. Correct validation errors in place. If someone changed the same field, reopen the group to review the latest values.

While the panel shows “正在保存设置” (saving settings), wait for the result. If a module needs to reload, Telepiplex waits 10 seconds by default after startup before checking the new instance’s health. Once the panel says “设置已生效” (settings applied), you can skip `/reload`.

For example, change the AI endpoint, API key and model together under `/rename_config`. Search also supports staging selected parameters across providers. Shared TMDB credentials, directories and roles, 115 authorization and migration repairs have separate controls.

| Module | Initial configuration |
| --- | --- |
| `download` | Complete 115 authorization and set save directories |
| Shared settings | Set category directories, Plex library mappings and TMDB credentials once |
| `search` | Set the Prowlarr address and API Key; configure TVDB and other metadata sources as needed |
| `rename` | Configure the file-mapping AI endpoint, API Key and model as needed; no TVDB settings |
| `sync` (optional) | Set the Plex address and Token; configure Fanart.tv as needed |

In the 115 directories and roles panel, create a directory with JSON such as `{"id":"movies","name":"Movies","path":"/Movies"}`. Assign the directory ID to a role such as manual downloads.

Define each 115 path once in `shared.directories`. Set labels and order separately for manual downloads and media categories in `shared.directory_roles`. A category appears in the manual menu only if added there. Use Telegram `/config` to set basic options before installing a Feature; edit advanced settings in the main YAML and use `/reload`.

When upgrading, retain the existing main file rather than replacing it with the new template. The first startup imports old `/config/plugins/<plugin_id>/config.yaml` files and retains the originals; subsequent operations use only the main file. Conflicting category paths or nonempty TMDB credentials stop migration and identify the relevant fields without exposing secrets. Central mode requires Download 2.3.0 or a newer compatible release; older Download versions are asked to upgrade rather than writing credentials to a disposable snapshot. Code rollback retains current settings and Tokens, and fails if the target schema cannot accept them.

Host 3.10.1 fixes retries after out-of-order upgrades. Dependencies are checked before preparing a release. A previously committed but inactive version can resume activation when its package contents and checksum match, rather than remaining blocked by `release_exists`. No version-directory deletion or configuration reset is needed. Previously failed Search 2.11.2 and Rename 2.4.6 updates can retry their original versions after the Host upgrade, without republishing Feature packages.

Wikipedia, Wikidata, Douban, and AniList do not require API Keys. search has no AI configuration. rename uses AI only for file mappings that rules cannot resolve; AI cannot confirm work identity, override external metadata, or authorize deletion. Saving configuration through Telegram validates it and switches the running instance; a failed switch restores the old configuration and routes.

## Everyday use

### Search and download

Send an exact title, optionally with a year or explicit episode range:

```text
/s Interstellar 2014
/s Westworld
/s Westworld S01
/s Westworld S01E01
```

You can also send a work page link from Douban, Wikipedia, Wikidata, TVDB, TMDB, or AniList directly to the conversation. Do not prefix links with `/s`.

After you confirm a title, Telepiplex shows alternate cuts documented in the metadata, such as a director’s cut or an extended cut. Choose an edition to see releases with that label. Choose “不限版本” (Any edition) to include unlabeled releases. Once the search finishes, “切换版本” (Switch edition) filters the results without searching again. When a release specifies the framing, IMAX, OPEN (open matte), or WIDE (widescreen) appears after the file size.

Switch between 2160p, 1080p and “其他” (Other) to see the top eight releases in each tab. Telepiplex ranks releases using your `scoring` settings, then groups the selected releases under source headings. If a download link fails or cannot be matched to the selected release, the next eligible release takes its place when available. Select a release and confirm again to start the download.

Select the episode range if needed, then select a release number. Check the original title and destination folder before choosing “确认下载” (Confirm download). After the download, `rename` organizes your files if enabled. Otherwise, Telepiplex shows the destination and tells you it skipped automatic organization.

For confirmed works, the download confirmation shows existing videos in the expected 115 library folder. Confirming the download replaces the listed videos once the new files are verified, even if the extension changes. Only episodes actually mapped in the new download are eligible. Files moved to a local archive are outside this check.

If organization finds a new or changed conflict, choose “确认覆盖” (Confirm replacement) or “停止整理” (Stop organizing). Stopping or waiting 30 minutes keeps both copies. Ambiguous matches and unverifiable files require manual review. This requires Download 2.12.0, Rename 2.14.0 and Search 2.23.0 or compatible newer versions.

If you know the release name, try `/pr Interstellar 2014 2160p`. This searches the exact text you enter and skips title confirmation. The order by publication time stays fixed as you browse. Select the release and destination, then confirm the download.

Telepiplex checks the link after you confirm. If the link fails, times out or points to a different torrent than the one identified in the result, you return to the same search. Choose and confirm another release to start a download.

If you have a magnet link, send `/m` followed by the full link. **Choosing a folder immediately submits the download.** If the folder list is empty, open `/config`, choose “115 目录与用途” and set up “手动下载菜单”.

When at least two consecutive episodes have aired starting with episode 1, you can search for a pack or an individual episode. If 8 of 22 episodes have aired, the pack option accepts only releases that explicitly cover episodes 1–8 of that season. Search again for later episodes. Exiting the release preview ends the search without submitting a download.

Search requires an accurate media title. Descriptive discovery, typo inference, and screenshot recognition are not supported. Season 0, specials, OVA, OAD, and other extras are excluded from search. Unaired episodes, unknown air dates, or missing reliable episode inventories restrict the available selections; missing scope information is not guessed.

### Organize existing media

Send `/rename` and choose a folder on 115. In a category folder, Telepiplex skips works whose files still match the last successful run. If nothing has changed, the scan ends automatically. Use `/rename all` to check every work again, including its current title. Review the scan results before selecting “开始整理” (Start organizing). Telepiplex renames and moves files it can identify. Unidentified files stay in their original folders.

Typical output looks like this. Actual names come from confirmed metadata:

```text
真人电影/
└── 星际穿越 (2014) ⋯ Interstellar/
    └── Interstellar.mkv

真人剧集/
└── 西部世界 (2016) ⋯ Westworld/
    └── Westworld Season 01/
        ├── Westworld S01E01.mkv
        └── Westworld S01E01.chi.srt
```

Movie folders use `Chinese Title (Year) ⋯ Title`; series roots use `Chinese Title (Premiere Year) ⋯ Title`. The frozen naming title prefers source-backed Romaji for Japanese animation and English for live action and other animation. Movie filenames omit the year. All seasons share the series premiere year in the root folder; season folders and episode files omit it. Existing season/episode numbering stays in place. External subtitles retain their real extension. Verified subtitles use `.chi` or `.cht` based on their content. For multiple copies of the same film or episode, select the video to keep on the download card. Cleanup waits for all selections and a fresh check of the file tree. Cancelling or timing out preserves the files.

**Download cleanup and existing-media organization have different rules.** Download keeps videos that meet `minimum_video_size_mib` (default **100 MiB**) and SRT, ASS or SSA files verified by Caption for a specific video under the original-language policy. Non-English titles require Chinese-only subtitles, preferring Simplified Chinese. Subtitle decisions that need work or language evidence wait for Rename to confirm the work. Ambiguous tracks stay in place. The size threshold applies only to videos. Cleanup stops before deletion if no qualifying video exists. Without an active Caption installation, Download removes all non-video files as before. For existing media, `/rename` leaves unmatched files in place and reports them. See [Download cleanup](features/download/README.md).

### Fill gaps in external subtitles

Send `/caption`, choose a folder and confirm the scan. Telepiplex processes titles it can identify first, then asks you to resolve ambiguous titles or missing original languages one at a time. If movie 3 of 100 needs your input, the other 99 can finish first. Use “跳过本部” to leave all videos for that title untouched and come back later.

If no subtitle qualifies and a source is temporarily unavailable, Telepiplex waits two seconds and retries just the affected sources once, within the original time and candidate limits. Empty results, rate limits and requests for authorization do not trigger a retry.

In Telegram, choose **Reply** on the result message that offers subtitle follow-up and send `/caption`. For one video, review the file directly. For a batch, review the details and tap “核对未完成项”. Each page shows ten videos, with unfinished items first. Tap “开始补字幕” to start. Older messages with `/caption results <token>` and `/caption resume <token>` still work in the original chat.

- A manual scan skips verified successes and reports changed files separately.
- After download and organization, you can review unsuccessful searches and videos still waiting for a search together. Replaced or missing files are listed separately. You can continue with the verified videos in place. An incomplete directory listing or ambiguous organization records stop the whole attempt.

### Manage Plex

After installing and configuring `sync`, send `/scan`. Choosing one or all libraries immediately submits a scan request to Plex. Check progress in Plex. Manual scans do not create artwork, audio, or subtitle enhancement jobs.

Each scan menu accepts one submission. Repeated clicks show progress or the previous result. If the outcome is unclear, check Plex first. Send `/scan` again to start another scan.

Send `/sync` to see recent import jobs. Add a job number, for example `/sync 12`, to view its status or resume choosing artwork, audio, or subtitles.

Telepiplex does not mount 115 storage for Plex. Make media accessible to Plex through your existing setup. Organization does not automatically trigger a Plex scan. See the [sync documentation](features/sync/README.md) for the MCP management interface.

### Common commands

| Command | Purpose |
| --- | --- |
| `/start` | See available commands |
| `/plugin` | Install, update, and manage modules |
| `/config` | Set up connections, authorization, and folders, including before installation |
| `/reload` | Reload settings after editing the configuration file |
| `/auth` | Set up 115 authorization |
| `/s`, `/search` | Search by exact media title |
| `/pr` | Search using the original text and skip title confirmation |
| `/m`, `/magnet` | Submit a magnet link, for example `/m magnet:?xt=urn:btih:…` |
| `/rename` | Scan and organize existing media on 115 |
| `/caption` | Find external subtitles, scan a folder or resume an unfinished batch |
| `/scan` | Manually scan Plex libraries |
| `/sync` | Check Plex import jobs or resume a selection by job number |

Menus reflect enabled modules whose dependencies are available. One interaction can be active per user at a time. Use the current message's cancellation controls while a task runs. **Exit** closes an interaction before execution. **Cancel task** stops subsequent work and reports remote changes already made. **Cancel and roll back** is offered only when the completed changes have verifiable inverse operations. Canceling a download does not delete downloaded files.

The Host ends a search after 30 minutes waiting for input, 15 minutes without a status update while running, or 60 seconds without confirmation while canceling. You can then start a new task. Tasks already handed off to Download follow the download lifecycle.

## Configuration, logs, and updates

All persistent data lives under `/config`. Preserve the whole directory when backing up:

| Container path | Contents |
| --- | --- |
| `/config/config.yaml` | The sole authoritative file for all user configuration: Host, Telegram, shared settings, and Features |
| `/config/plugins/<plugin_id>/config.yaml` | Legacy configuration backup retained after first migration; no longer an active configuration source |
| `/config/plugins/<plugin_id>/config.yaml.example` | Installed Feature package defaults for reference; not a user configuration editing entry point |
| `/config/plugins` | Module versions, environments, and persistent state |
| `/config/logs` | Logs grouped by Host startup session |

Follow the current logs:

```bash
docker logs -f telepiplex
```

Each Host startup creates a session directory under `/config/logs/`, containing `telepiplex.human.log`, `telepiplex.machine.jsonl`, and corresponding `feature-<plugin_id>` views. Human logs provide a Chinese business timeline; JSONL preserves structured diagnostics. Sensitive fields are redacted. Complete sessions are retained for at most 30 startups and 30 days.

Update Features through `/plugin`. The Host refreshes the official catalog at startup and checks again every six hours by default. Available updates are sent to the authorized user; the transaction runs only after they select “Confirm update” (确认更新). Telepiplex never updates silently. It verifies the package, checks a separate new process, drains old work, and switches routes. A failed update keeps the old version.

Updating the Host image requires recreating the container:

```bash
docker compose pull
docker compose up -d
```

Host and Feature releases are independent. Updating the image does not update installed modules. When a Feature requires a newer Host API, update the Host first, then update Features in dependency order.

<details>
<summary><strong>Advanced configuration, offline installation, and compatibility</strong></summary>

### Advanced/offline operations

Use `/plugin` buttons for normal installation. To select an exact version or local artifact, use `/plugin install <name@version|artifact.tpx>` or `/plugin update <name@version|artifact.tpx>`. Both also accept an existing absolute `.tpx` path inside the container.

Each module panel accepts only the first install or update choice. Send `/plugin` again for another action. If the result does not arrive, use `/plugin status <plugin_id>` to check the active version and state. For 60 seconds after a rollback, repeating the command for the same module in the same chat returns the previous result if the version is unchanged. This prevents an accidental switch back.

The first two examples below illustrate historical version syntax only. Choose an available, compatible version from your catalog when using them:

```text
/plugin install search@1.0.0
/plugin update search@1.0.0
/plugin enable search
/plugin disable search
/plugin rollback search
/plugin remove search
/plugin status search
/plugin doctor
```

`plugins.catalog` accepts an HTTPS URL or local file. The official rolling endpoint is `https://raw.githubusercontent.com/countott/telepiplex/catalog/catalog.yaml`. Feature Releases include a complete catalog snapshot; save it as `/config/plugins/catalog.yaml` and point the configuration there if needed. Offline use also requires the corresponding artifacts and runtime dependencies.

The legacy default catalog is `<plugins.root>/catalog.yaml`; Telepiplex falls back to the official URL only when that legacy file is missing. An existing legacy file remains local, and every other explicit local path preserves its local configuration intent even when its file is missing. Failed remote refreshes preserve the last valid catalog.

### Large directories and older configurations

download's `enable_tree_snapshot_references` defaults to off, with a complete-tree limit of 1,000 descendant nodes. Enable it only after both download and rename support paged snapshots. When enabled, the limit becomes 20,000 nodes and depth 8, with all pages and digests checked before organization. Snapshot databases currently have no automatic garbage collection, so disk use grows with tasks. Preserve both modules' snapshots and active tasks before rollback. See [download](features/download/README.md) and [rename](features/rename/README.md) for the procedure.

Once both Features include SDK 2.5.1, the optional [offline snapshot tool](archive/audits/2026-12-15-runtime-optimization.md#历史快照维护) can compact verified historical pages. It defaults to a read-only preview. Restore compacted pages to plain JSON before downgrading either Feature.

The current search-to-organization flow uses `media_metadata v2`. Read each module's migration notes before upgrading older installations: search removes its old AI configuration through a package migration, while sync's old `ai:` section needs the treatment described in its documentation. Do not assume active tasks from older versions can migrate automatically.

### Local image

Source builds use the separate image identity `telepiplex:latest`:

```bash
./build.sh
TELEPIPLEX_IMAGE=telepiplex:latest \
TELEPIPLEX_PULL_POLICY=never \
docker compose up -d
```

Local builds do not change the official `ghcr.io/countott/telepiplex:latest` image.

</details>

<details>
<summary><strong>Architecture, releases, and development</strong></summary>

### Host and Features

The Host owns Telegram access, command routing, durable tasks and events, configuration, and module lifecycles. Each Feature runs in its own Python virtual environment and subprocess. Capabilities are called over Unix Domain Sockets under the temporary `/tmp/telepiplex` directory. Business source is not bundled into the Host image, and Features do not directly import one another.

Host API 1.12 adapts legacy release counts to the installed Search package’s limit. Host API 1.11 supports shared settings navigation, path semantics and package-specific timeout bounds. Host API 1.10 adds authenticated configuration reads and field-level writes, with one main YAML and isolated process snapshots. It retains optional dependencies and caption segments from Host API 1.9, next-action choices from Host API 1.8, operation segments from Host API 1.7, milestones from Host API 1.6, and configuration migrations from Host API 1.5. Each module declares its `host_api` range and dependencies in `manifest.yaml`.

### Independent releases

#### Current source versions

The v3 main YAML stores directory references, shared credentials and one automatic subtitle setting. The previous [storage diagnosis](archive/audits/2026-11-11-115-pagination-diagnosis.md), [Provider configuration](archive/audits/2026-11-11-search-provider-config-and-review.md), and [format topology](docs/media-release-format-topology.md) remain historical evidence. Centralization does not resolve the previously unconfirmed 115 service issues. The table lists source versions. See [GitHub Releases](https://github.com/countott/telepiplex/releases) for published versions.

| Component | Version |
| --- | --- |
| Host | `3.19.0` |
| SDK | `2.9.0` |
| `download` | `2.12.0` |
| `search` | `2.23.0` |
| `rename` | `2.14.0` |
| `sync` | `2.2.2` |
| `caption` | `1.12.2` |

On Host 3.19.0, update Download, Search and Rename in that order. Search prefers verified Douban titles in Simplified Chinese, followed by Wikipedia and TMDB. After the first successful run, Rename skips unchanged works. If 115 returns `770004`, Rename stops and identifies the affected folder.

Search picks up to eight top-ranked releases per resolution, then groups them by source. If a link cannot be verified, the next eligible release takes its place. Select a release and confirm again to download. Search displays known specs immediately and checks file names in the background. You can select a release while the row shows “补全中”. The download completion message omits the specs. Reply to a subtitle result with `/caption` to see details or resume.

To upgrade from 3.18.1, update Host first, then Search and Download. Selecting a series shows its poster. Choose “重选作品” to return to the original poster grid.

For magnet-only releases, public P2P metadata lookup is off by default. It only applies to indexers marked public. Peers can see your server IP address and the resource identifier. To enable it, send `/search_config` and choose “Prowlarr 连接与搜索参数” → “通过公共 P2P 补全磁力规格” → “启用” → “确认保存 1 项”.

The post-rename prompt for a series still expires after 60 seconds. Rename organizes verified sidecars with their videos and requests external subtitles only for uncovered videos. Disabling automatic retrieval leaves bundled subtitle inspection active.

Host 3.19.0 checks the existing v2 file and migrates it to v3 when behavior can be preserved. If a field is ambiguous, the original file stays in place. Inspect the field in Telegram /config, repair it and retry. Compatible Features can still be managed and updated. Code rollback keeps the latest credentials and settings. Exporting a configuration for an older Host fails if it would change behavior.

Use the cancel button for pending handoffs. Reply to the subtitle result with `/caption` to see details or review the remaining files. See the [local test results for iterations 16–20](archive/audits/2026-12-18-iterations-16-20.md) (in Chinese). Earlier SDK versions cannot read the new `episode_range` field.

`main` is the active source branch for Core/Host and all five Features. The Host uses `telepiplex-v<semver>` tags, with release commits verified as contained in remote `main`. The release workflow publishes `ghcr.io/<owner>/telepiplex:<semver>` and `latest`, then creates a GitHub Release titled `Telepiplex <semver>` for that tag explicitly marked **Latest**. An ordinary `main` push does not update official images or Latest entry points.

Features use independent `<plugin_id>-v<semver>` tags and immutable `.tpx` artifacts identified by `name@version`. The Feature version in `manifest.yaml` must match its package version. Changed contents require a new version; published identities are not overwritten. Feature Releases do not take the Latest label, and Host Releases contain no Feature or catalog assets.

Each Feature release updates `catalog.yaml` and its checksum on the `catalog` branch. Entries record artifact URLs, SHA-256, source commits, compatibility ranges, and capability dependencies. The Feature Release also includes a complete catalog snapshot.

The five modules are new technical identities whose original tags were `download-v1.0.0`, `search-v1.0.0`, `rename-v1.0.0`, `sync-v1.0.0`, and `caption-v0.1.0`. These are historical starting tags, not current version recommendations. Old `plugin_id` installations do not migrate automatically to the new identities. Retired-branch maintenance is recorded in the [archive notes](archive/branches/2026-07-26-feature-telepiplex-core.md).

### Development and verification

See the [Telegram writing guide (Chinese)](docs/telegram-copy.md) for prompts, buttons, and command descriptions.

| Directory | Contents |
| --- | --- |
| `app/` | Host runtime, Telegram interactions, and module management |
| `sdk/` | Feature SDK and shared contracts |
| `features/` | Source, configuration, and tests for the five Features |
| `tools/` | `.tpx` builders, release validation, and audit tools |
| `examples/echo_feature/` | Minimal Feature example |
| `tests/` | Host, SDK, and cross-module contract tests |
| [`archive/`](archive/README.md) | Historical plans, audits, validation records and retired scripts |

Maintainers work in a Git checkout using Codex CLI. See [AGENTS.md](AGENTS.md) for the workflow. Run these commands from the repository root. Run `setup` on first use and after dependency changes to prepare Python 3.12, the SDK and the test dependencies for all five Features.

```bash
bash scripts/dev.sh setup
bash scripts/dev.sh test
```

Use `bash scripts/dev.sh test search` to test a single Feature. The script uses `$HOME/.local/share/telepiplex/venv` and installs Python 3.12 through uv if needed. On Linux, install `fonts-noto-cjk` and `libarchive-tools` for Chinese rendering and RAR extraction tests.

| Operation | Trigger | Result |
| --- | --- | --- |
| Push source | Fast-forward `main` from the Git checkout without pushing tags | Updates the source and preserves existing releases |
| Preview | Select `main` and **Run workflow** in [Build Telepiplex](https://github.com/countott/telepiplex/actions/workflows/build.yml), or push changes to that workflow on `main` | Tests the Host and all five Features and keeps preview artifacts for three days |
| Release | Verify the commit on remote `main` and push one new tag at a time for each component with a version increase | The [Host workflow](.github/workflows/release.yml) publishes images and Latest. The [Feature workflow](.github/workflows/release-feature.yml) publishes a package and updates the catalog. |

Deployment machines only need to pull the published image and plugins. The old folder sync and Unraid User Scripts publishing process has been retired.

</details>

## License

Telepiplex is available under the [MIT License](LICENSE). Third-party dependencies retain their respective licenses; module directories contain the relevant notices.
