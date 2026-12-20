import React, {type ReactNode} from 'react';
import Link from '@docusaurus/Link';
import Translate from '@docusaurus/Translate';
import {useBlogPost} from '@docusaurus/plugin-content-blog/client';
import TOCCollapsible from '@theme/TOCCollapsible';
import BlogPostItemHeaderTitle from '@theme/BlogPostItem/Header/Title';
import BlogPostItemHeaderInfo from '@theme/BlogPostItem/Header/Info';
import BlogPostItemHeaderAuthors from '@theme/BlogPostItem/Header/Authors';

export default function BlogPostItemHeader(): ReactNode {
  const {isBlogPostPage, metadata: {frontMatter}, toc} = useBlogPost();

  return (
    <header>
      {isBlogPostPage ? (
        <p className="articleReturnLink">
          <Link to="/blog"><Translate id="blog.returnToIndex">Back to all articles</Translate></Link>
        </p>
      ) : null}
      <BlogPostItemHeaderTitle />
      <BlogPostItemHeaderInfo />
      <BlogPostItemHeaderAuthors />
      {isBlogPostPage && !frontMatter.hide_table_of_contents && toc.length > 0 && (
        <TOCCollapsible
          className="articleContents"
          toc={toc}
          minHeadingLevel={frontMatter.toc_min_heading_level}
          maxHeadingLevel={frontMatter.toc_max_heading_level}
        />
      )}
    </header>
  );
}
