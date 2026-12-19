import type {ReactNode} from 'react';
import Link from '@docusaurus/Link';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';

export function useReferencePath(relativePath: string): string {
  const {siteConfig} = useDocusaurusContext();
  // customFields retain the deployment base before Docusaurus appends a locale.
  return String(siteConfig.customFields!.referencePath) + relativePath;
}

export default function ReferenceLink({relativePath, children, className}: {
  relativePath: string;
  children: ReactNode;
  className?: string;
}): ReactNode {
  const href = useReferencePath(relativePath);
  // MkDocs is served at the same origin, outside the Docusaurus router.
  return (
    <Link href={`pathname://${href}`} target="_self" autoAddBaseUrl={false} className={className}>
      {children}
    </Link>
  );
}
