import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import FooterLinkItem from '@theme-original/Footer/LinkItem';
import type {Props} from '@theme/Footer/LinkItem';

export default function LocalizedLinkItem({item}: Props) {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  // Both translations share one static directory outside the localized SPA.
  if (item.href?.endsWith('/privacy/')) {
    const href = currentLocale === 'zh-CN' ? item.href + 'zh-CN.html' : item.href;
    return <a className="footer__link-item" href={href}>{item.label}</a>;
  }
  return <FooterLinkItem item={item} />;
}
