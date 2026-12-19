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

- `src/pages/index.tsx` contains the homepage, with an interactive diagram backed by an evaluated reporting-agent project, a definition graph and links to executable projects.
- `static/media/scenes/` contains simulator stills and the receiving-area clip with its WebP poster. See [capture credits](SCENE-CAPTURES.md).
- `content/docs/scenes/` describes what each simulation models and how to open the previews.
- `content/docs/intro.mdx` and `src/components/SystemExplainer/` explain the decision model and its definitions.
- `content/docs/demo/` describes the Desktop client and links to public releases.
- `content/docs/start.mdx` provides first-run paths for Desktop and Core; its Chinese counterpart lives under `i18n/zh-CN/docusaurus-plugin-content-docs/current/`.
- `content/docs/interactive-evaluation.mdx` follows a real SimCraft request and response through a definition-v1 report.
- `content/blog/` contains engineering notes.
- `i18n/zh-CN/` contains Chinese pages and interface strings.

Keep English and Chinese content in sync. For Core installation and behavior,
use the repository's [technical reference](../docs/index.md) and
[Core package metadata](../pyproject.toml). Check the
[public release page](https://github.com/MINDS-THU/OptPilot/releases) before
changing the Desktop download copy.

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
the scene gallery and full-size images in both languages, the first-result and
download routes, keyboard access, on-demand video playback and its MP4 link,
engineering-note navigation, language switching and the combined reference route. Build both sites
and combine them into `site/` as CI does, then run the tests from `website/`.

```sh
npx --no-install playwright install chromium
npm run test:smoke
```

Set `SITE_SMOKE_ROOT` to an absolute combined-output directory for an isolated
local build. The test server listens only on loopback and mounts `/OptPilot/`,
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
