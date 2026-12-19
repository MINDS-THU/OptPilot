import type {ReactNode} from 'react';
import OriginalLink from '@theme-original/MDXComponents/A';
import type {Props} from '@theme/MDXComponents/A';

import {useReferencePath} from '@site/src/components/ReferenceLink';

const publishedReference = 'https://minds-thu.github.io/OptPilot/reference/';

export default function MdxLink(props: Props): ReactNode {
  const reference = useReferencePath('');
  if (props.href?.startsWith(publishedReference)) {
    const relativePath = props.href.slice(publishedReference.length);
    // Keep source Markdown links valid on GitHub. The built site links to the
    // copy of the manual assembled next to the localized product pages.
    return (
      <OriginalLink
        {...props}
        href={`pathname://${reference}${relativePath}`}
        target={props.target ?? '_self'}
        autoAddBaseUrl={false}
      />
    );
  }
  return <OriginalLink {...props} />;
}
