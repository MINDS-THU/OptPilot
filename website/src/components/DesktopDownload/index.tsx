import {useEffect, type ReactNode} from 'react';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useBrokenLinks from '@docusaurus/useBrokenLinks';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {useHistorySelector} from '@docusaurus/theme-common';
import CodeBlock from '@theme/CodeBlock';
import {assets, desktopRelease, file, legacyDesktop, releaseNotes, releases, storeUrl, type Package} from './release';
import styles from './styles.module.css';

type Platform = Exclude<Package, 'deb'>;
const {version, date, macSigning} = desktopRelease;

function useChinese() {
  return useDocusaurusContext().i18n.currentLocale === 'zh-CN';
}

function HelpLink({id, children}: {id: string; children: ReactNode}) {
  // The user can close a disclosure without changing the URL fragment.
  return <Link to={`#${id}`} onClick={() => document.getElementById(id)?.setAttribute('open', '')}>
    {children}
  </Link>;
}

function PlatformIcon({platform}: {platform: Platform}) {
  return (
    <svg width="36" height="36" viewBox="0 0 32 32" fill="currentColor" aria-hidden="true">
      {platform === 'mac' && <path d="M22.4 1c.25 3.6-2.67 7-6.26 7.06C15.93 4.76 19 1.38 22.4 1ZM28 22.6c-.64 1.87-1.47 3.56-2.72 5.28-1.27 1.79-2.58 3.1-4.48 3.1-1.68 0-2.78-1.08-5.02-1.08-2.18 0-3.47 1.08-5.03 1.08-1.86 0-3.33-1.59-4.62-3.48C2.56 22.3 1.48 15.4 4.52 11.36c1.48-1.99 3.72-3.12 6.12-3.12 2 0 3.76 1.29 5.19 1.29 1.31 0 3.5-1.46 5.95-1.46 2.4 0 4.69 1.03 6.1 3.04-5.13 3.09-4.99 9.01.12 11.49Z" />}
      {platform === 'win' && <path d="M2 2h13v13H2zM17 2h13v13H17zM2 17h13v13H2zM17 17h13v13H17z" />}
      {platform === 'linux' && <>
        <path d="M16 1c-5 0-6.7 3.6-6.7 8.2 0 4-5.6 7.5-5.6 13.7 0 3 5.4 7.2 12.3 7.2s12.3-4.2 12.3-7.2c0-6.2-5.6-9.7-5.6-13.7C22.7 4.6 21 1 16 1Z" />
        <g fill="var(--optpilot-surface)">
          <path d="M12 12q4 4 8 0c1 4.8 6 8.7 3 13-3.1 4.6-11 4.6-14 0-3-4.3 2-8.2 3-13Z" />
          <ellipse cx="13.5" cy="8.3" rx="1.7" ry="2.4" /><ellipse cx="18.5" cy="8.3" rx="1.7" ry="2.4" />
          <path d="M12.5 11Q16 8 19.5 11L16 13Z" />
        </g>
        <circle cx="13.9" cy="8.5" r=".82"/><circle cx="18.1" cy="8.5" r=".82"/>
        <path d="M7 21q-3 0-4 3l-2 3q0 2 5 3l5 1q4-1 2-4l-4-5ZM25 21q3 0 4 3l2 3q0 2-5 3l-5 1q-4-1-2-4l4-5Z" />
      </>}
    </svg>
  );
}

export function LegacyDesktop({children}: {children: ReactNode}) {
  return legacyDesktop ? <>{children}</> : null;
}

export function ReleaseNotes() {
  const zh = useChinese();
  return <a href={releaseNotes}>{zh ? '发行说明' : 'Release notes'} ↗</a>;
}

export function MacSignature() {
  const zh = useChinese();
  if (macSigning === 'notarized') {
    return zh ? 'macOS 版已使用 Developer ID 签名并通过 Apple 公证。' : 'The macOS app is signed with Developer ID and notarized by Apple.';
  }
  if (macSigning === 'developer-id') {
    return zh ? 'macOS 版已使用 Developer ID 签名，尚未确认公证状态。' : 'The macOS app is signed with Developer ID. Notarization is unconfirmed.';
  }
  return zh ? 'macOS 版采用临时签名，未经 Apple 公证。' : 'The macOS app has an ad hoc signature and is not notarized.';
}

function WindowsStore() {
  const zh = useChinese();
  if (!storeUrl) {
    return <span>{zh ? 'Microsoft Store 暂未上架' : 'Microsoft Store · Not yet listed'}</span>;
  }
  return <a className={styles.alternate} href={storeUrl}>
    {zh ? '前往 Microsoft Store' : 'Open Microsoft Store'} ↗
  </a>;
}

function Installer({id, platform}: {id: Package; platform: string}) {
  const zh = useChinese();
  const bytes = desktopRelease.bytes[id];
  const format = id === 'linux' ? 'AppImage' : file(id).split('.').pop()!.toUpperCase();
  const size = `${Math.round(bytes / 1e6)} MB`;
  const label = id === 'win'
    ? (zh ? '下载 EXE（未签名）' : 'EXE (unsigned)')
    : (zh ? `下载 ${format}` : `Download ${format}`);
  return (
    <a className={id === 'deb' ? styles.alternate : styles.download}
      href={`${assets}/${file(id)}`} download={file(id)}
      aria-label={`${!zh && id === 'win' ? 'Download ' : ''}${label}, ${platform}, ${size}`}>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4" />
      </svg>
      {id === 'deb' ? format : label}<span>{size}</span>
    </a>
  );
}

function Platforms() {
  const zh = useChinese();
  const options = [
    {id: 'mac', name: 'macOS', cpu: zh ? 'Apple 芯片 · arm64' : 'Apple silicon · arm64',
      hint: zh ? '将 OptPilot 拖入「应用程序」。' : 'Drag OptPilot into Applications.'},
    {id: 'win', name: 'Windows', cpu: 'Intel / AMD · x64',
      hint: <WindowsStore />},
    {id: 'linux', name: 'Linux', cpu: zh ? '图形桌面 · x64' : 'Graphical desktop · x64'},
  ] as const;
  return (
    <div className={styles.sheet}>
      <div className={styles.release}>
        <strong>v{version}</strong>
        <time dateTime={date}>
          {new Date(date).toLocaleDateString(zh ? 'zh-CN' : 'en-US', {
            year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC',
          })}
        </time>
        <ReleaseNotes />
        <a href={releases}>{zh ? '所有版本' : 'All releases'} ↗</a>
      </div>
      <div className={styles.platforms}>
        {options.map(option => (
          <section className={styles.platform} key={option.id} aria-label={option.name}>
            <div className={styles.os}>
              <PlatformIcon platform={option.id} />
              <div><h2>{option.name}</h2><span>{option.cpu}</span></div>
            </div>
            <Installer id={option.id} platform={`${option.name} ${option.cpu}`} />
            <div className={styles.hint}>
              {option.id === 'linux'
                ? <><span>Debian / Ubuntu</span><Installer id="deb" platform="Linux x64" /></>
                : option.hint}
            </div>
          </section>
        ))}
      </div>
      <div className={styles.checks}>
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.4"/>
        </svg>
        <span><MacSignature />{' '}{zh ? 'Windows 独立版 EXE 未签名。' : 'The standalone Windows EXE is unsigned.'}</span>
        <HelpLink id="verify">{zh ? '如何校验' : 'How to verify'}</HelpLink>
        <a href={`${assets}/SHA256SUMS.txt`} download="SHA256SUMS.txt">SHA256SUMS.txt ↓</a>
      </div>
    </div>
  );
}

export function Checksums() {
  const zh = useChinese();
  return <>
    <p>{zh
      ? '在下载目录打开终端，运行与你的安装包对应的命令。将输出的完整哈希值与 SHA256SUMS.txt 中同名文件的记录比对。如果不一致，请停止安装并重新下载。'
      : 'In the download folder, run the command for your installer. Compare the full hash with the entry for that filename in SHA256SUMS.txt. If they differ, stop and download the installer again.'}</p>
    <CodeBlock language="bash" title="macOS">{`shasum -a 256 "${file('mac')}"`}</CodeBlock>
    <CodeBlock language="powershell" title="Windows · PowerShell">{`(Get-FileHash -Algorithm SHA256 -LiteralPath "${file('win')}").Hash`}</CodeBlock>
    <CodeBlock language="bash" title="Linux · AppImage">{`sha256sum "${file('linux')}"`}</CodeBlock>
    <CodeBlock language="bash" title="Linux · Debian / Ubuntu">{`sha256sum "${file('deb')}"`}</CodeBlock>
  </>;
}

export function Help({children, title, id}: {children: ReactNode; title: string; id: string}) {
  useBrokenLinks().collectAnchor(id);
  const hash = useHistorySelector(({location}) => location.hash);
  // Reveal deep links from Getting Started and the download panel after hydration.
  useEffect(() => {
    if (hash !== '#' + id) return;
    const item = document.getElementById(id);
    if (item instanceof HTMLDetailsElement) {
      item.open = true;
      item.scrollIntoView({behavior: 'instant'});
    }
  }, [hash, id]);
  return (
    <details className={styles.help} id={id}>
      <summary>{title}</summary>
      <div>{children}</div>
    </details>
  );
}

export default function DesktopDownload({children}: {children: ReactNode}) {
  const zh = useChinese();
  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <h1>{zh ? '下载 OptPilot Desktop' : 'Download OptPilot Desktop'}</h1>
        <p>
          {legacyDesktop
            ? (zh ? '当前可下载的 Desktop 0.2.0 内置 Python 和 Asteria 三层工厂。' : 'Desktop 0.2.0 includes Python and the Asteria factory example. ')
            : (zh ? '客户端内置 Python，可从项目库下载中英文示例。' : 'Desktop includes Python. Download examples in English or Chinese from the project library. ')}
          <HelpLink id="projects">
            {legacyDesktop
              ? (zh ? '官网演示使用 Desktop 0.3.0' : 'The demos use Desktop 0.3.0')
              : (zh ? '打开演示项目' : 'Open the demo projects')} ↓
          </HelpLink>
        </p>
      </header>
      <Platforms />
      <section className={styles.firstRun}>
        <img src={useBaseUrl('/media/scenes/asteria-factory.webp')} alt="" width="1600" height="900" />
        <div>
          <h2>{zh ? '首次启动' : 'Your first launch'}</h2>
          {legacyDesktop ? (
            <>
              <p>{zh ? 'OptPilot 会自动打开 Asteria 三层工厂。对比三种派车规则，看看发运量最高的方案是否也有最高的准时率。'
                : 'On a fresh install, OptPilot opens the Asteria factory. Compare three dispatch policies to see which ships the most orders and which delivers the highest on-time rate.'}</p>
              <p>{zh
                ? <>以后可以从项目菜单选择 <strong>Open example project…</strong> 重新打开示例。</>
                : <>To revisit the example, choose <strong>Open example project…</strong> from the project menu.</>}</p>
            </>
          ) : (
            <p>{zh
              ? <>在<strong>首页 → 项目库</strong>选择语言和示例项目，下载并导入一份副本。打开项目结构，在关系图里双击评测，查看报告和回放。</>
              : <>Choose a language and an example under <strong>Home → Project library</strong>. Download and import a copy, then double-click an evaluation in the project graph to explore its report and replay.</>}</p>
          )}
        </div>
      </section>
      {children}
      <div className={styles.bottom}>
        <a href={`${releases}/latest`}>{zh ? 'GitHub 最新发行版' : 'Latest GitHub release'} ↗</a>
        <a href="https://github.com/MINDS-THU/OptPilot/blob/main/SUPPORT.md">{zh ? '获取支持' : 'Get support'} ↗</a>
      </div>
    </div>
  );
}
