import useBaseUrl from '@docusaurus/useBaseUrl';

export const projectLinks = {
  code: 'https://github.com/MINDS-THU/OptPilot',
};

export function useGettingStartedUrl(): string {
  return useBaseUrl('/docs/start');
}
