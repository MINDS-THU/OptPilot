import {readdirSync, readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import type {PrismTheme} from 'prism-react-renderer';
import type {Config} from '@docusaurus/types';
import type * as Preset from '@docusaurus/preset-classic';

const siteUrl = process.env.SITE_URL ?? 'https://minds-thu.github.io';
const baseUrl = process.env.SITE_BASE_URL ?? '/OptPilot/';
const siteRoot = baseUrl.replace(/\/?$/, '/');
const referencePath = `${siteRoot}reference/`;

// Docusaurus does not generate a blog index for an empty collection.
const hasArticles = readdirSync(resolve(__dirname, 'content/blog'))
  .some(name => /^[^_.].*\.mdx?$/.test(name));
const articleLink = {to: '/blog', label: 'Articles'};

function referenceLink(relativePath = '') {
  return {
    // Use the same-origin manual outside the SPA and leave the locale suffix
    // off. The combined site checker verifies these routes after MkDocs builds.
    href: `pathname://${referencePath}${relativePath}`,
    autoAddBaseUrl: false,
    target: relativePath ? '_self' : '_blank',
    className: 'referenceLink',
  };
}

// Resolve the same syntax roles against the current site palette in both modes.
const codeTheme: PrismTheme = {
  plain: {color: 'var(--optpilot-ink)', backgroundColor: 'var(--ifm-code-background)'},
  styles: [
    {types: ['comment', 'prolog', 'doctype', 'punctuation'], style: {color: 'var(--optpilot-ink-soft)'}},
    {types: ['keyword', 'operator', 'tag', 'builtin'], style: {color: 'var(--ifm-color-primary)', fontWeight: '600'}},
    {types: ['class-name', 'function', 'attr-name'], style: {color: 'var(--optpilot-code-function)'}},
    {types: ['number', 'constant', 'boolean', 'variable'], style: {color: 'var(--optpilot-code-constant)'}},
    {types: ['string', 'attr-value', 'regex'], style: {color: 'var(--optpilot-code-string)'}},
  ],
};

const config: Config = {
  title: 'OptPilot',
  tagline:
    'Optimize decisions in complex systems.',
  favicon: 'img/optpilot-mark.png',

  future: {
    v4: true,
  },

  url: siteUrl,
  baseUrl,
  customFields: {
    referencePath,
    // Homepage excerpts and the full tutorial always use the runnable example.
    fabFirstSteps: readFileSync(resolve(__dirname, '../catalog/wafer_fab/first_steps.py'), 'utf8'),
    fabSource: readFileSync(resolve(__dirname, '../catalog/wafer_fab/define.py'), 'utf8'),
  },

  organizationName: 'MINDS-THU',
  projectName: 'OptPilot',

  onBrokenLinks: 'throw',

  i18n: {
    defaultLocale: 'en',
    locales: ['en', 'zh-CN'],
    localeConfigs: {
      en: {
        label: 'English',
      },
      'zh-CN': {
        label: '中文',
      },
    },
  },

  presets: [
    [
      'classic',
      {
        docs: {
          path: 'content/docs',
          sidebarPath: false,
        },
        blog: hasArticles && {
          path: 'content/blog',
          onUntruncatedBlogPosts: 'ignore',
          showReadingTime: true,
          postsPerPage: 'ALL',
          blogTitle: 'Articles',
          blogDescription:
            'Explore system models, optimization tasks, candidate solutions and evaluations in OptPilot.',
          blogSidebarTitle: 'All articles',
          blogSidebarCount: 0,
        },
        pages: {
          path: 'src/pages',
        },
        theme: {
          customCss: './src/css/custom.css',
        },
      } satisfies Preset.Options,
    ],
  ],

  themeConfig: {
    image: 'img/optpilot-social-card.png',
    colorMode: {
      defaultMode: 'light',
      respectPrefersColorScheme: false,
    },
    navbar: {
      title: 'OptPilot',
      logo: {
        alt: 'OptPilot',
        src: 'img/optpilot-mark.svg',
      },
      items: [
        {to: '/docs/start', label: 'Getting Started', position: 'left'},
        {to: '/docs/scenes', label: 'Examples', position: 'left'},
        ...(hasArticles ? [{...articleLink, position: 'left' as const}] : []),
        {to: '/docs/ecosystem', label: 'Where it fits', position: 'left'},
        {to: '/docs/demo', label: 'Download', position: 'right'},
        {
          href: 'https://github.com/MINDS-THU/OptPilot',
          label: 'GitHub',
          position: 'right',
          className: 'githubLink',
        },
        {...referenceLink(), label: 'Documentation', position: 'right'},
        {
          type: 'localeDropdown',
          position: 'right',
        },
      ],
    },
    footer: {
      style: 'dark',
      links: [
        {
          title: 'Product',
          items: [
            {
              label: 'Getting Started',
              to: '/docs/start',
            },
            {
              label: 'Examples',
              to: '/docs/scenes',
            },
            {label: 'OptPilot Core', to: '/docs/start#run-a-comparison-with-core'},
            {
              label: 'OptPilot Desktop',
              to: '/docs/start#desktop',
            },
          ],
        },
        {
          title: 'Learn',
          items: [
            {label: 'Where it fits', to: '/docs/ecosystem'},
            ...(hasArticles ? [articleLink] : []),
            {
              label: 'Choosing a Runner',
              ...referenceLink('capabilities/'),
            },
            {
              label: 'Results and Evidence',
              ...referenceLink('evidence/'),
            },
            {
              label: 'Documentation',
              ...referenceLink(),
            },
          ],
        },
        {
          title: 'Project',
          items: [
            {
              label: 'GitHub',
              href: 'https://github.com/MINDS-THU/OptPilot',
            },
            {
              label: 'Issues',
              href: 'https://github.com/MINDS-THU/OptPilot/issues',
            },
            {
              label: 'Windows privacy policy',
              href: `${siteRoot}privacy/`,
            },
            {
              label: 'Core License (Apache-2.0)',
              href: 'https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE',
            },
          ],
        },
      ],
      copyright: '© OptPilot contributors · MINDS-THU',
    },
    prism: {
      additionalLanguages: ['bash', 'python'],
      theme: codeTheme,
      darkTheme: codeTheme,
    },
    metadata: [
      {
        name: 'keywords',
        content:
          'OptPilot, complex systems, system optimization, decision policies, versioned evaluation, MINDS-THU',
      },
    ],
  } satisfies Preset.ThemeConfig,
};

export default config;
