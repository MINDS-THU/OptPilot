import {useEffect, useRef, useState, type ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useBrokenLinks from '@docusaurus/useBrokenLinks';
import Heading from '@theme/Heading';
import Layout from '@theme/Layout';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';

import ReferenceLink from '@site/src/components/ReferenceLink';
import SceneShowcase, {DemoVideo} from '@site/src/components/SceneShowcase';
import CoreExample from '@site/src/components/CoreExample';
import WalkthroughTranscript from '@site/src/components/WalkthroughTranscript';
import DecisionMap from '@site/src/components/DecisionMap';
import styles from './index.module.css';

function DesktopOverview() {
  return (
    <div className={styles.walkthroughIntro}>
      <p>
        <Translate id="home.walkthrough.context">In OptPilot Desktop, tell an agent what you want to improve and what constraints you face. The agent can use your documents or code to help you break the problem into optimization tasks, define the environment interface and decide how to evaluate solutions. Desktop includes OptPilot Core, which tracks versions and records experiments. The project graph shows which environment, task and candidate each evaluation uses.</Translate>
      </p>
      <p className={styles.connections}>
        <Translate id="home.walkthrough.agents">Desktop connects to Codex, Claude Code, Gemini CLI, OpenCode and DeepSeek Harness through ACP.</Translate>{' '}
        <Translate id="home.walkthrough.switch" values={{project: <Link href="https://github.com/farion1231/cc-switch">CC Switch</Link>}}>
          {'On macOS, Windows and Linux, the built-in {project} manager lets you configure accounts and model providers, sync local usage records and view estimated costs.'}
        </Translate>
      </p>
      <div className={styles.agentWork}>
        <div>
          <h3><Translate id="home.walkthrough.environment">Model or connect a system</Translate></h3>
          <p><Translate id="home.walkthrough.environment.body">An agent can draft a simulation from process descriptions and equipment data or write an adapter for an existing model or API. Check the model assumptions and test the interface before comparing solutions.</Translate></p>
        </div>
        <div>
          <h3><Translate id="home.walkthrough.candidates">Develop candidates</Translate></h3>
          <p><Translate id="home.walkthrough.candidates.body">Ask the agent to write a new dispatch rule, wrap an existing policy as a candidate or turn a search algorithm into a candidate generator that proposes new rules.</Translate></p>
        </div>
        <div>
          <h3><Translate id="home.walkthrough.experiments">Run and compare trials</Translate></h3>
          <p><Translate id="home.walkthrough.experiments.body">Set the objective, constraints and budget. With the tools and permissions you provide, the agent can run trials, check where the decisions diverged and suggest what to test next.</Translate></p>
        </div>
      </div>
    </div>
  );
}

function Walkthrough() {
  const desktopGuide = useBaseUrl('/docs/start#desktop');
  const video = useRef<HTMLVideoElement>(null);
  const timeline = useRef<HTMLOListElement>(null);
  const [chapter, setChapter] = useState(0);
  const [showCover, setShowCover] = useState(true);
  const chapters = [
    [0, translate({id: 'tour.atlas', message: 'Atlas'})],
    [11, translate({id: 'tour.library', message: 'Library'})],
    [23, translate({id: 'tour.graph', message: 'Project graph'})],
    [45, translate({id: 'tour.rules', message: 'Compare rules'})],
    [66, translate({id: 'tour.wait', message: 'Wait times'})],
    [80, translate({id: 'tour.candidate', message: 'New candidate'})],
    [103, translate({id: 'tour.evaluation', message: 'Evaluation'})],
    [132, translate({id: 'tour.details', message: 'Node details'})],
    [156, translate({id: 'tour.export', message: 'Export the project'})],
  ] as const;

  // Follow playback on narrow screens without shifting the video vertically.
  useEffect(() => {
    const list = timeline.current;
    if (!list || list.scrollWidth <= list.clientWidth) return;
    const item = list.children[chapter].getBoundingClientRect();
    const bounds = list.getBoundingClientRect();
    if (item.left < bounds.left || item.right > bounds.right) {
      list.scrollLeft += item.left - bounds.left - (bounds.width - item.width) / 2;
    }
  }, [chapter]);

  function playFrom(time: number) {
    const player = video.current;
    if (!player) return;
    setShowCover(false);
    player.currentTime = time;
    player.play().catch(() => player.focus({preventScroll: true}));
  }

  return (
    <section className={styles.walkthrough} id="desktop" aria-labelledby="walkthrough-title">
      <div className={styles.container}>
        <p className={styles.kicker}>OptPilot Desktop</p>
        <div className={styles.heading}>
          <Heading as="h2" id="walkthrough-title">
            <Translate id="home.walkthrough.title">Define tasks and run experiments with an agent</Translate>
          </Heading>
          <Link to="/docs/demo"><Translate id="home.start.download">Download Desktop</Translate> <span aria-hidden="true">→</span></Link>
        </div>
        <DesktopOverview />
        <figure className={styles.recording} id="walkthrough">
          <div className={styles.recordingIntro}>
            <span><Translate id="home.walkthrough.case">Wafer Fab with Codex</Translate> · <time dateTime="PT3M">03:00</time></span>
            <p><Translate id="home.walkthrough.steps">This walkthrough uses an existing Wafer Fab task, “Raise shift output during vehicle maintenance”. Codex compares two dispatch rules, then writes and tests a third. Open the evaluation node to inspect the candidate and its code, then export the project.</Translate></p>
          </div>
          <DemoVideo id="walkthrough" videoRef={video}
            onPlayCover={showCover ? () => {
              playFrom(0);
              requestAnimationFrame(() => video.current?.focus({preventScroll: true}));
            } : undefined}
            onEnded={() => {setChapter(0); setShowCover(true);}}
            onTimeChange={seconds => setChapter(chapters.reduce<number>((i, [start], j) => seconds >= start ? j : i, 0))}
            name={translate({id: 'home.walkthrough.video', message: 'Wafer Fab in OptPilot Desktop. Test a dispatch rule with Codex, inspect its code and export the project.'})} />
          <ol ref={timeline} className={styles.chapters}>
            {chapters.map(([time, title], index) => (
              <li key={time}>
                <button type="button" aria-current={index === chapter ? 'step' : undefined} onClick={() => playFrom(time)}>
                  <span>{Math.floor(time / 60)}:{String(time % 60).padStart(2, '0')}</span>
                  {title}
                </button>
              </li>
            ))}
          </ol>
        </figure>
        <WalkthroughTranscript />
        <div className={styles.links}>
          <Link href={desktopGuide}><Translate id="home.start.desktop">Follow the Desktop guide</Translate> <span aria-hidden="true">→</span></Link>
          <ReferenceLink relativePath="definition-contracts/"><Translate id="home.model.link">Read the definition reference</Translate> <span aria-hidden="true">↗</span></ReferenceLink>
          <Link to="/docs/ecosystem"><Translate id="home.ecosystem">Where OptPilot fits in complex systems</Translate> <span aria-hidden="true">→</span></Link>
        </div>
      </div>
    </section>
  );
}

export default function Home(): ReactNode {
  const scenes = useBaseUrl('/docs/scenes');
  const brokenLinks = useBrokenLinks();
  brokenLinks.collectAnchor('core');
  brokenLinks.collectAnchor('fab-example');
  brokenLinks.collectAnchor('desktop');
  brokenLinks.collectAnchor('walkthrough');
  brokenLinks.collectAnchor('example-projects');

  return (
    <Layout
      title={translate({id: 'home.meta.title', message: 'Optimize decisions in complex systems'})}
      description={translate({id: 'home.meta.description', message: 'Define optimization tasks across a complex system. Clear interfaces help agents develop solutions, test changes and manage experiments in OptPilot.'})}>
      <main className={styles.main}>
        <section className={styles.hero} aria-labelledby="home-title">
          <div className={styles.heroCopy}>
            <h1 id="home-title"><Translate id="home.hero.title">Optimize decisions in complex systems</Translate></h1>
            <p><Translate id="home.hero.lead">From Agentic AI systems to power grids, decisions about system design, scheduling and execution affect one another.</Translate></p>
            <p><Translate id="home.hero.scope">Use OptPilot to define optimization tasks with clear interfaces and compare solutions under the same conditions. Agents can help develop solutions and manage experiments.</Translate></p>
            <div className={styles.actions}>
              <Link href="#example-projects">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <rect x="3" y="3" width="7" height="7" rx="1.5" />
                  <rect x="14" y="3" width="7" height="7" rx="1.5" />
                  <rect x="3" y="14" width="7" height="7" rx="1.5" />
                  <rect x="14" y="14" width="7" height="7" rx="1.5" />
                </svg>
                <Translate id="home.hero.projects">Explore projects</Translate>
              </Link>
              <Link href="#core">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m4 5 7 7-7 7m9-1h7" /></svg>
                <Translate id="home.hero.core">Try OptPilot Core</Translate>
              </Link>
              <Link href="#walkthrough">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="12" cy="12" r="9.5" />
                  <path d="m10 8 6 4-6 4Z" />
                </svg>
                <Translate id="home.hero.walkthrough">Watch walkthrough</Translate>
              </Link>
              <Link to="/docs/demo">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M12 3v12m-5-5 5 5 5-5M3 15v4a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-4" />
                </svg>
                <Translate id="home.start.download">Download Desktop</Translate>
              </Link>
            </div>
          </div>
          <DecisionMap />
        </section>

        <section className={styles.scenes} id="example-projects" aria-labelledby="scene-title">
          <div className={styles.container}>
            <div className={styles.heading}>
              <Heading as="h2" id="scene-title"><Translate id="home.scenes.title">Example projects</Translate></Heading>
              <Link href={scenes}><Translate id="home.scenes.link">View project details</Translate> <span aria-hidden="true">→</span></Link>
            </div>
            <SceneShowcase />
          </div>
        </section>

        <CoreExample />
        <Walkthrough />
      </main>
    </Layout>
  );
}
