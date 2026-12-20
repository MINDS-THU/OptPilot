# OptPilot Website

The Docusaurus site hosts the English and Simplified Chinese product pages. The
same GitHub Pages deployment places the English MkDocs reference under
`/reference/`.

## Local development

From this directory with Node.js 20 or newer:

```bash
npm ci
npm start
```

The default site URL is `http://localhost:3000/OptPilot/`. Use
`npm start -- --locale zh-CN` to work on the Chinese locale.

## Content

- `src/pages/index.tsx` introduces decisions in complex systems, three examples, the definition graph and a Desktop walkthrough of the Wafer Fab project with Codex.
- `static/media/scenes/` contains the three simulator stills and their silent hover previews. The gallery precedes Core and Desktop. A click opens the full recording with native controls, while a direct link opens it paused. See [capture credits](SCENE-CAPTURES.md).
- `static/media/demos/{en,zh-CN}/` holds the Desktop recordings. Each of `wafer-fab`, `automated-lab`, `three-floor-factory` and `walkthrough` has an MP4, a JPG poster and a matching WebVTT track. The selected site language determines the recording. The player keeps captions off by default because the video already includes the text. Link directly to a scene with `?demo=automated-lab#example-projects`.
- Each 03:00 `walkthrough` covers nine chapters in OptPilot Desktop 0.3.0, from the environment atlas and project library to export and reimport. Each language has five exchanges across two native Codex sessions. In the first session, Codex compares two existing dispatch rules and checks how the model measures waiting time. In the second, Codex works on a project copy with those results, adds a third candidate and its evaluation, and tests the new rule locally. At 02:12 the recording follows the evaluation to the linked candidate and opens `policies.py`. At 02:36, select **Export project** at the right end of the workspace tabs, preview the package and save it.
- We recorded the node inspection, export and reimport in the updated Desktop client. We composited its export button into the earlier Codex sessions and the six project overviews, preserving the original conversations, timing and audio.
- The cover uses the opening atlas frame, with the empty subtitle strip clipped. On mouse hover, `walkthrough-preview.mp4` plays 4.75 seconds of the atlas without audio unless reduced motion is enabled. Clicking the cover or any chapter reveals native controls on the full recording. The edit keeps the entire Desktop window in view, shortens waits and places captions below the window. The pointer follows the click and hover positions logged during capture. The local model name is masked. The toolbar and posters use the current OptPilot mark.
- Keep each recording with its own captions, on-page excerpts and `conversation.md`. The original comparison is in `comparison.json` and the third rule’s trial is in `five-second.json`. Both files contain local simulation results. Registering an evaluation adds its definition to the graph. Running a local trial does not create a formal evaluation report.
- The interface node shows [first_steps.py](../catalog/wafer_fab/first_steps.py). The other nodes show sections of [define.py](../catalog/wafer_fab/define.py) with the relevant imports. Preserve each pair of section markers when editing the Python example.
- `content/docs/scenes/` links each Desktop example to the corresponding recording and explains the tradeoffs.
- `content/docs/intro.mdx` retains the original concepts page for existing links. The primary navigation opens `/docs/start`.
- Both download guides render the same [Desktop release record](src/components/DesktopDownload/release.ts). Keep it on the last public version until the four GitHub installers and `SHA256SUMS.txt` are anonymously downloadable. Copy the release date (UTC) and exact byte counts. Use `developer-id` only for a verified signed macOS app and `notarized` only after verifying notarization of that release. The standalone Windows EXE stays separate from Microsoft Store. Leave `storeId` null until the public listing for OptPilot has been verified. A reserved ID or an internal MSIX package does not establish availability.
- `content/docs/start.mdx` and its translation share commands and results in `src/components/GettingStarted/`. Use `#run-a-comparison-with-core` for the Python path and `#desktop` for Desktop. Use the `desktop-` prefix on headings inside the Desktop guide so direct links select the matching path.
- `content/docs/interactive-evaluation.mdx` follows a real SimCraft request and response through a definition-v1 report.
- `content/blog/` holds articles and the topic definitions.
- `i18n/zh-CN/` contains Chinese pages and interface strings.

Keep English and Chinese content in sync. For Core installation and behavior,
use the repository's [technical reference](../docs/index.md) and
[Core package metadata](../pyproject.toml). Check the
[public release page](https://github.com/MINDS-THU/OptPilot/releases) before
changing the Desktop download copy.

## Adding articles

When the collection is empty, the site omits the Articles links, pages and
feeds. Adding an article and rebuilding restores them automatically.

Add matching `YYYY-MM-DD-slug.md` files under `content/blog/` and
`i18n/zh-CN/docusaurus-plugin-content-blog/`. Use the article publication date,
the same slug and tag keys, a localized title and a one-sentence description.
Include a `{/* truncate */}` marker after the opening paragraph. To link a
paper, set `paper` in front matter to the original URL and cite it in the
body. Readers can filter all articles by topic at `/blog?topic=generator`.

Choose the topics that describe the main contribution. The two `tags.yml` files
supply labels, descriptions and stable permalinks.

| Key | Scope |
| --- | --- |
| `environment` | System models and environment interfaces |
| `task` | Decision problems, task instances and task suites |
| `candidate` | A specific policy, program or design |
| `generator` | Methods that create or improve candidates |
| `evaluation` | Test procedures, metrics, comparisons and evidence |
| `architecture` | Platform engineering, storage and execution |

## Validation

```bash
npm run typecheck
npm run build
npm run serve
```

The build writes both locales to `build/`. The
[Pages workflow](../.github/workflows/docs.yml) combines that directory with a
strict MkDocs build. Set `SITE_URL` and `SITE_BASE_URL` when serving the
combined build from a different host or path.

After combining both outputs, check navigation, anchors and assets from the repository root:

```sh
uv run python scripts/check_site_links.py site --base-path /OptPilot/
```

The browser smoke suite uses Chromium at desktop and mobile sizes. It covers
the decision diagram, recorded comparisons, the scene gallery and its
full-size images, keyboard navigation, language switching, first-run and
download routes, and the combined reference. Build both sites and combine
them into `site/` as CI does, then run the tests from `website/`.

```sh
npx --no-install playwright install chromium
npm run test:smoke
```

Set `SITE_SMOKE_ROOT` to an absolute combined-output directory for an isolated
local build. Set `SITE_SMOKE_PORT` to use a free port when 4173 is already
in use. The test server listens only on loopback and mounts `/OptPilot/`,
matching GitHub Pages. Failed checks retain screenshots and traces in
`test-results/`; CI uploads them without deploying a pull request.

Label development-only commands and Desktop features explicitly until the corresponding release is published. Core's Apache-2.0 license does not apply to the separately developed Desktop client. Verify installer filenames, signing state and checksum availability against the actual release assets when updating download instructions.

## Dependency maintenance

The lockfile includes patched transitive build/development dependencies. Scoped
`overrides` keep Docusaurus's worker pool, webpack serialization, Express query
parser and SockJS UUID dependency on patched versions until their parents adopt
them. Recheck the overrides when updating Docusaurus; do not use `npm audit fix
--force` to downgrade the framework. Validate an update with `npm audit`, the
bilingual build using `DOCUSAURUS_SSG_WORKER_THREADS=2` to exercise the pool, and
the browser smoke suite. The development server's SockJS transport still uses
the supported CommonJS `uuid.v4()` entry point.
