import React, {type ReactNode} from 'react';
import clsx from 'clsx';
import Link from '@docusaurus/Link';
import {useHistory} from '@docusaurus/router';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {
  HtmlClassNameProvider,
  useHistorySelector,
  PageMetadata,
  ThemeClassNames,
} from '@docusaurus/theme-common';
import BlogLayout from '@theme/BlogLayout';
import BlogListPageStructuredData from '@theme/BlogListPage/StructuredData';
import styles from './styles.module.css';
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

// Stable tag permalinks keep shared filters independent of the UI language.
const topicOrder = ['environment', 'task', 'candidate', 'generator', 'evaluation', 'architecture'];
const topicKey = (path: string) => path.replace(/\/$/, '').split('/').pop()!;

function Content({metadata, items, sidebar}: Props): ReactNode {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const zh = currentLocale === 'zh-CN';
  const history = useHistory();
  const query = new URLSearchParams(useHistorySelector(({location}) => location.search));
  const posts = items.map(({content}) => content.metadata);
  const tags = new Map(posts.flatMap(post =>
    post.tags.map(tag => [topicKey(tag.permalink), tag] as const),
  ));
  const topics = [...tags].sort(([a], [b]) => topicOrder.indexOf(a) - topicOrder.indexOf(b));
  const selected = query.get('topic') ?? '';
  const topic = tags.get(selected);
  const visible = topic
    ? posts.filter(post => post.tags.some(tag => tag.permalink === topic.permalink))
    : posts;

  function selectTopic(key?: string) {
    const params = new URLSearchParams(query);
    params.delete('type'); // Drop the retired filter from previously shared links.
    if (key) params.set('topic', key);
    else params.delete('topic');
    history.push({search: params.toString()});
  }

  return (
    <BlogLayout sidebar={sidebar}>
      <div className={styles.archive}>
        <h1>{metadata.blogTitle}</h1>
        <div className={styles.filters}>
          <div className={styles.filter} role="group" aria-label={zh ? '主题' : 'Topic'}>
            <strong>{zh ? '主题' : 'Topic'}</strong>
            <div>
              <button type="button" aria-pressed={!topic} onClick={() => selectTopic()}>{zh ? '全部' : 'All'}</button>
              {topics.map(([key, tag]) => (
                <button type="button" key={key} aria-pressed={selected === key}
                  onClick={() => selectTopic(key)}>{tag.label}</button>
              ))}
            </div>
          </div>
          {topic?.description && <p className={styles.scope}>{topic.description}</p>}
        </div>
        <div className={styles.count}>
          <span role="status">{zh ? '共 ' + visible.length + ' 篇' : visible.length + (visible.length === 1 ? ' article' : ' articles')}</span>
          {topic && <button type="button" onClick={() => selectTopic()}>{zh ? '清除筛选' : 'Clear filters'}</button>}
        </div>
        {visible.map(({permalink, title, description, date, tags, frontMatter}) => {
          const paper = typeof frontMatter.paper === 'string' ? frontMatter.paper : null;
          const published = new Date(date).toISOString().slice(0, 10);
          return (
            <article key={permalink} className={styles.row}>
              <time dateTime={published}>{published}</time>
              <div>
                <h2><Link to={permalink}>{title}</Link></h2>
                <p>{description}</p>
                <div className={styles.labels}>
                  {tags.map(tag => <button type="button" key={tag.permalink}
                    onClick={() => selectTopic(topicKey(tag.permalink))}>{tag.label}</button>)}
                </div>
              </div>
              {paper && <a className={styles.paper} href={paper}>
                {paper.includes('arxiv.org') ? 'arXiv' : paper.includes('openreview.net') ? 'OpenReview' : (zh ? '论文原文' : 'Paper')} <span aria-hidden="true">↗</span>
              </a>}
            </article>
          );
        })}
      </div>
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
