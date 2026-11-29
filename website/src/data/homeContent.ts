import useDocusaurusContext from '@docusaurus/useDocusaurusContext';

export const projectLinks = {
  code: 'https://github.com/MINDS-THU/OptPilot',
};

export function useGettingStartedUrl(): string {
  const {siteConfig} = useDocusaurusContext();
  return new URL('getting-started/', siteConfig.customFields?.referenceUrl as string).href;
}
