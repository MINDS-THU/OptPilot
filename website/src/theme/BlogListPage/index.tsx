import React, {type ReactNode} from 'react';
import clsx from 'clsx';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {
  HtmlClassNameProvider,
  PageMetadata,
  ThemeClassNames,
} from '@docusaurus/theme-common';
import BlogLayout from '@theme/BlogLayout';
import BlogListPageStructuredData from '@theme/BlogListPage/StructuredData';
import BlogListPaginator from '@theme/BlogListPaginator';
import BlogPostItems from '@theme/BlogPostItems';
import SearchMetadata from '@theme/SearchMetadata';
import type {Props} from '@theme/BlogListPage';

function Metadata({metadata}: Props): ReactNode {
  const {
    siteConfig: {title: siteTitle},
  } = useDocusaurusContext();
  const {blogDescription, blogTitle, permalink} = metadata;
  const title = permalink === '/' ? siteTitle : blogTitle;

  return (
    <>
      <PageMetadata title={title} description={blogDescription} />
      <SearchMetadata tag="blog_posts_list" />
    </>
  );
}

function Content({metadata, items, sidebar}: Props): ReactNode {
  const {
    i18n: {currentLocale},
  } = useDocusaurusContext();
  const zh = currentLocale === 'zh-CN';
  const notesIndex = useBaseUrl('/blog');
  const methodPage = useBaseUrl('/docs/intro');
  const casesPage = useBaseUrl('/docs/scenes');
  const isIndex = metadata.permalink.replace(/\/$/, '') === notesIndex.replace(/\/$/, '');
  const featured = isIndex ? items.find(
    ({content}) => /\/agent-workflow-evidence\/?$/.test(content.metadata.permalink),
  ) : undefined;
  const archive = featured ? items.filter(item => item !== featured) : items;
  return (
    <BlogLayout sidebar={sidebar}>
      <header className="blogIndexHeader">
        <h1>{metadata.blogTitle}</h1>
        <div>
          {isIndex ? <>
            <p>{zh ? '如何定义系统改动，在指定条件下做对照，并沿着记录复核结果。' : 'How to define a system change, compare it under specified conditions, and trace the result to evidence.'}</p>
            <p>
              <Link to={methodPage}>{zh ? '工作原理' : 'How OptPilot works'}</Link>
              <span aria-hidden="true"> · </span>
              <Link to={casesPage}>{zh ? '查看实测案例' : 'Explore measured examples'}</Link>
            </p>
          </> : metadata.blogDescription}
        </div>
      </header>
      {featured && (
        <section aria-labelledby="featured-note-title" className="margin-top--lg">
          <h2 id="featured-note-title">{zh ? '方法与实例' : 'Featured method'}</h2>
          <BlogPostItems items={[featured]} />
        </section>
      )}
      <section aria-labelledby="notes-archive-title" className="margin-top--lg">
        <h2 id="notes-archive-title">{zh ? '技术笔记与版本记录' : 'Technical notes and release history'}</h2>
        <BlogPostItems items={archive} />
      </section>
      <BlogListPaginator metadata={metadata} />
    </BlogLayout>
  );
}

export default function BlogListPage(props: Props): ReactNode {
  return (
    <HtmlClassNameProvider
      className={clsx(
        ThemeClassNames.wrapper.blogPages,
        ThemeClassNames.page.blogListPage,
      )}>
      <Metadata {...props} />
      <BlogListPageStructuredData {...props} />
      <Content {...props} />
    </HtmlClassNameProvider>
  );
}
