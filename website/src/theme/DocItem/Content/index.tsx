import {useDoc} from '@docusaurus/plugin-content-docs/client';
import type {Props} from '@theme/DocItem/Content';
import Content from '@theme-original/DocItem/Content';
import MobileTOC from '@theme-original/DocItem/TOC/Mobile';

export default function DocItemContent({children}: Props) {
  const {frontMatter, toc} = useDoc();
  // The theme inserts the page title immediately before these children.
  return (
    <Content>
      {!frontMatter.hide_table_of_contents && toc.length > 0 && <MobileTOC />}
      {children}
    </Content>
  );
}
