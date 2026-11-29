import {useRef, useState, type ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import useIsBrowser from '@docusaurus/useIsBrowser';
import Heading from '@theme/Heading';
import Layout from '@theme/Layout';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';

import {projectLinks, useGettingStartedUrl} from '@site/src/data/homeContent';
import styles from './index.module.css';

function DesktopDemo(): ReactNode {
  const {i18n} = useDocusaurusContext();
  const isBrowser = useIsBrowser();
  const media = useBaseUrl('/media/optpilot-desktop-demo');
  const player = useRef<HTMLVideoElement>(null);
  const [started, setStarted] = useState(false);
  const [failed, setFailed] = useState(false);
  const label = translate({id: 'homepage.demo.label', message: 'OptPilot Desktop demo'});

  function play() {
    const video = player.current;
    if (!video) return;

    setStarted(true);
    void video.play().catch((error: DOMException) => {
      if (error.name !== 'AbortError') setFailed(true);
    });
    requestAnimationFrame(() => video.focus());
  }

  return (
    <figure className={styles.demo} aria-label={label}>
      <video
        ref={player}
        aria-label={label}
        controls={started || !isBrowser}
        tabIndex={started || !isBrowser ? 0 : -1}
        preload="none"
        playsInline
        poster={media + '-poster.webp'}
        src={media + '.mp4'}
        onPlay={() => setStarted(true)}
        onError={() => setFailed(true)}>
        <track kind="captions" src={media + '.en.vtt'} srcLang="en" label="English" default={i18n.currentLocale === 'en'} />
        <track kind="captions" src={media + '.zh-CN.vtt'} srcLang="zh-CN" label="中文" default={i18n.currentLocale === 'zh-CN'} />
        <a href={media + '.mp4'}><Translate id="homepage.demo.open">Open the video file</Translate></a>
      </video>
      {failed ? (
        <div className={styles.demoError} role="status">
          <Translate id="homepage.demo.error">The video could not play here.</Translate>
          <a href={media + '.mp4'}><Translate id="homepage.demo.open">Open the video file</Translate></a>
        </div>
      ) : isBrowser && !started && (
        <button className={styles.demoPlay} type="button" onClick={play}>
          <span className={styles.playIcon} aria-hidden="true" />
          <Translate id="homepage.demo.play">Watch the desktop demo</Translate>
        </button>
      )}
    </figure>
  );
}

export default function Home(): ReactNode {
  const gettingStarted = useGettingStartedUrl();
  return (
    <Layout
      title={translate({id: 'homepage.meta.title', message: 'Experiments for iterative optimization'})}
      description={translate({id: 'homepage.meta.description', message: 'Compare candidate solutions on shared cases and use trial evidence to guide the next iteration.'})}>
      <main>
        <section className={styles.hero} aria-labelledby="home-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <div className={styles.heroCopy}>
              <Heading as="h1" id="home-title" className={styles.heroTitle}>
                <Translate id="homepage.hero.title">Did the new solution improve?</Translate>
              </Heading>
              <p className={styles.heroLead}>
                <Translate id="homepage.hero.lead">OptPilot is an open-source framework for iterative optimization. Compare policies, programs or parameters under the same conditions and use the evidence from each trial to decide what to change next.</Translate>
              </p>
              <div className={styles.heroActions}>
                <Link className="button button--primary" href={gettingStarted}><Translate id="homepage.hero.getStarted">Run your first experiment</Translate> →</Link>
                <Link className={styles.inlineLink} href={projectLinks.code}>GitHub ↗</Link>
              </div>
            </div>
            <DesktopDemo />
          </div>
        </section>
        <section className={styles.section} aria-labelledby="workflow-title">
          <div className={styles.container}>
            <Heading as="h2" id="workflow-title"><Translate id="homepage.workflow.title">From a baseline to the next candidate</Translate></Heading>
            <ol className={styles.workflowList}>
              <li>
                <Heading as="h3"><Translate id="homepage.workflow.define.title">Define a comparison</Translate></Heading>
                <p><Translate id="homepage.workflow.define.description">Choose the cases and evaluation metric. OptPilot saves the exact versions of each candidate, case and evaluator before running.</Translate></p>
              </li>
              <li>
                <Heading as="h3"><Translate id="homepage.workflow.run.title">Inspect individual trials</Translate></Heading>
                <p><Translate id="homepage.workflow.run.description">Trace a score back to the measurements, evidence and errors recorded for that trial.</Translate></p>
              </li>
              <li>
                <Heading as="h3"><Translate id="homepage.workflow.decide.title">Test the next revision</Translate></Heading>
                <p><Translate id="homepage.workflow.decide.description">Submit your own revision or let a generator propose new candidates within a budget.</Translate></p>
              </li>
            </ol>
          </div>
        </section>
      </main>
    </Layout>
  );
}
