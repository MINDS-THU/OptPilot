import {themes as prismThemes} from 'prism-react-renderer';
import type {Config} from '@docusaurus/types';
import type * as Preset from '@docusaurus/preset-classic';

const siteUrl = process.env.SITE_URL ?? 'https://minds-thu.github.io';
const baseUrl = process.env.SITE_BASE_URL ?? '/OptPilot/';
const referencePath = `${baseUrl.replace(/\/?$/, '/')}reference/`;

function referenceLink(relativePath = '') {
  return {
    // Use the same-origin manual outside the SPA and leave the locale suffix
    // off. The combined site checker verifies these routes after MkDocs builds.
    href: `pathname://${referencePath}${relativePath}`,
    autoAddBaseUrl: false,
    target: '_self',
    className: 'referenceLink',
  };
}

const config: Config = {
  title: 'OptPilot',
  tagline:
    'Optimize decisions across system design, operations, and execution.',
  favicon: 'img/optpilot-mark.svg',

  future: {
    v4: true,
  },

  url: siteUrl,
  baseUrl,
  customFields: {referencePath},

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
        blog: {
          path: 'content/blog',
          onUntruncatedBlogPosts: 'ignore',
          showReadingTime: true,
          blogTitle: 'Engineering Notes',
          blogDescription:
            'Implementation notes, system models, and evaluation methods.',
          blogSidebarTitle: 'All engineering notes',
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
    image: 'img/optpilot-social-card.svg',
    colorMode: {
      defaultMode: 'light',
      respectPrefersColorScheme: false,
    },
    navbar: {
      title: 'OptPilot',
      logo: {
        alt: 'MINDS-THU',
        src: 'img/MINDS-THU.png',
      },
      items: [
        {
          to: '/docs/intro',
          position: 'left',
          label: 'How it works',
        },
        {to: '/docs/scenes', label: 'Examples', position: 'left'},
        {
          ...referenceLink(),
          label: 'Documentation',
          position: 'left',
        },
        {to: '/docs/demo', label: 'Download', position: 'right'},
        {
          href: 'https://github.com/MINDS-THU/OptPilot',
          label: 'GitHub',
          position: 'right',
        },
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
              label: 'How it works',
              to: '/docs/intro',
            },
            {
              label: 'Examples',
              to: '/docs/scenes',
            },
            {
              label: 'OptPilot Desktop',
              to: '/docs/demo',
            },
          ],
        },
        {
          title: 'Learn',
          items: [
            {
              label: 'Getting Started',
              to: '/docs/start',
            },
            {
              label: 'Choosing a Runner',
              ...referenceLink('capabilities/'),
            },
            {
              label: 'Results and Evidence',
              ...referenceLink('evidence/'),
            },
            {
              label: 'Engineering Notes',
              to: '/blog',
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
              label: 'Core License (Apache-2.0)',
              href: 'https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE',
            },
          ],
        },
      ],
      copyright: '© OptPilot contributors · MINDS-THU',
    },
    prism: {
      theme: prismThemes.github,
      darkTheme: prismThemes.dracula,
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
