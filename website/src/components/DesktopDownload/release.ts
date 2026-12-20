// Update this record from the published Desktop release, separately from example
// packages. Leave storeId null until the public Store listing has been verified.
type DesktopRelease = {
  version: string;
  date: string;
  bytes: Record<Package, number>;
  macSigning: 'ad-hoc' | 'developer-id' | 'notarized';
  storeId: string | null;
};

const suffixes = {
  mac: 'macOS-arm64.dmg',
  win: 'Windows-x64.exe',
  linux: 'Linux-x64.AppImage',
  deb: 'Linux-x64.deb',
};
export type Package = keyof typeof suffixes;

export const desktopRelease: DesktopRelease = {
  version: '0.2.0',
  date: '2026-11-29',
  bytes: {mac: 491294503, win: 414151025, linux: 699667701, deb: 547209616},
  macSigning: 'ad-hoc',
  storeId: null,
};

export const releases = 'https://github.com/MINDS-THU/OptPilot/releases';
export const releaseNotes = `${releases}/tag/v${desktopRelease.version}`;
export const assets = `${releases}/download/v${desktopRelease.version}`;
export const file = (id: Package) => `OptPilot-${desktopRelease.version}-${suffixes[id]}`;
export const legacyDesktop = desktopRelease.version === '0.2.0';

// A reserved product ID alone does not make a listing available.
export const storeUrl = desktopRelease.storeId
  ? `https://apps.microsoft.com/detail/${desktopRelease.storeId}`
  : null;
