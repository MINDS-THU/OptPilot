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
  version: '0.3.1',
  date: '2026-12-22',
  bytes: {mac: 249519496, win: 216615810, linux: 279536359, deb: 210717052},
  macSigning: 'notarized',
  storeId: null,
};

export const releases = 'https://github.com/MINDS-THU/OptPilot/releases';
export const releaseNotes = `${releases}/tag/v${desktopRelease.version}`;
export const assets = `${releases}/download/v${desktopRelease.version}`;
export const file = (id: Package) => `OptPilot-${desktopRelease.version}-${suffixes[id]}`;

// A reserved product ID alone does not make a listing available.
export const storeUrl = desktopRelease.storeId
  ? `https://apps.microsoft.com/detail/${desktopRelease.storeId}`
  : null;
