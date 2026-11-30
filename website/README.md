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

- `src/pages/index.tsx` contains the homepage and its Desktop demo player.
- `static/media/` contains the demo recording, poster and English and Chinese captions.
- `content/docs/intro.mdx` and `src/components/OverviewPage/` explain the experiment model.
- `content/docs/demo/` describes the Desktop client and links to public releases.
- `content/docs/start.mdx` provides the first-run path; its Chinese counterpart lives under `i18n/zh-CN/docusaurus-plugin-content-docs/current/`.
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

Label development-only commands and Desktop features explicitly until the corresponding release is published. Core's Apache-2.0 license does not apply to the separately developed Desktop client. Verify installer filenames, signing state and checksum availability against the actual release assets when updating download instructions.
