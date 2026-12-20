import {useEffect, useRef, useState, type ReactNode, type Ref} from 'react';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {useHistory} from '@docusaurus/router';
import {useHistorySelector} from '@docusaurus/theme-common';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';
import {translate} from '@docusaurus/Translate';

import styles from './styles.module.css';

function sceneDescriptions() {
  return [
    {
      id: 'wafer-fab',
      name: translate({id: 'scene.fab.name', message: 'Wafer Fab'}),
      alt: translate({id: 'scene.fab.alt', message: 'Wafer fabrication tools and transport lanes in the three-dimensional cleanroom view'}),
      duration: '1:31',
      note: translate({id: 'scene.fab.note', message: 'Two tools sit side by side. Why does the carrier still have to wait?'}),
    },
    {
      id: 'automated-lab',
      name: translate({id: 'scene.lab.name', message: 'Automated Chemistry Lab'}),
      alt: translate({id: 'scene.lab.alt', message: 'Instrument stations, robot arms and mobile carriers in the three-dimensional laboratory view'}),
      duration: '1:30',
      note: translate({id: 'scene.lab.note', message: 'Can the lab test all nine samples before the shift ends?'}),
    },
    {
      id: 'three-floor-factory',
      name: translate({id: 'scene.asteria.name', message: 'Three-floor Machining & Assembly Plant'}),
      alt: translate({id: 'scene.asteria.alt', message: 'Cutaway of the three-floor plant showing machining and logistics floors'}),
      duration: '1:32',
      note: translate({id: 'scene.asteria.note', message: 'Should the next lift take materials up or finished goods down?'}),
    },
  ] as const;
}

type Scene = ReturnType<typeof sceneDescriptions>[number]['id'];

function stillName(id: Scene) {
  return id === 'three-floor-factory' ? 'asteria-factory' : id;
}

function SceneImage({src, alt}: {src: string; alt: string}): ReactNode {
  return <img className={styles.image} src={src} alt={alt} width={1600} height={900} loading="lazy" decoding="async" />;
}

function canPreview(pointerType: string) {
  return pointerType === 'mouse' &&
    window.matchMedia('(hover: hover) and (prefers-reduced-motion: no-preference)').matches;
}

function PreviewClip({src}: {src: string}) {
  return (
    <video
      aria-hidden="true" muted playsInline autoPlay src={src}
      onPlaying={e => e.currentTarget.classList.add(styles.visible)}
    />
  );
}

function PlayBadge({duration}: {duration: string}) {
  return (
    <span className={styles.play}>
      <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="currentColor">
        <path d="M2 1L11 6L2 11Z"/>
      </svg>
      {duration}
    </span>
  );
}

function WalkthroughCover({media, onPlay}: {media: string; onPlay: () => void}) {
  const [hover, setHover] = useState(false);
  return (
    <button type="button" className={styles.cover}
      aria-label={translate({id: 'tour.play', message: 'Play the three-minute Wafer Fab walkthrough with Codex'})}
      onPointerEnter={event => setHover(canPreview(event.pointerType))}
      onPointerLeave={() => setHover(false)}
      onClick={onPlay}>
      <img src={media + '.jpg'} width={1920} height={1080} alt="" />
      {hover && <PreviewClip src={media + '-preview.mp4'} />}
      <PlayBadge duration="3:00" />
    </button>
  );
}

export function DemoVideo({id, name, videoRef, onTimeChange, onPlayCover, onEnded}: {
  id: Scene | 'walkthrough';
  name: string;
  videoRef?: Ref<HTMLVideoElement>;
  onTimeChange?: (seconds: number) => void;
  onPlayCover?: () => void;
  onEnded?: () => void;
}): ReactNode {
  const {i18n: {currentLocale, localeConfigs}} = useDocusaurusContext();
  const media = useBaseUrl(`/media/demos/${currentLocale}/${id}`);
  const [failed, setFailed] = useState(false);
  const covered = Boolean(onPlayCover) && !failed;
  const open = translate({id: 'scene.video.open', message: 'Open video file'});
  return (
    <div className={styles.player} data-walkthrough={id === 'walkthrough' || undefined}>
      <video
        ref={videoRef}
        onTimeUpdate={onTimeChange && (event => onTimeChange(event.currentTarget.currentTime))}
        onEnded={onEnded}
        controls={!covered}
        aria-hidden={covered || undefined}
        playsInline
        preload={id === 'walkthrough' ? 'metadata' : 'none'}
        src={media + '.mp4'}
        poster={media + '.jpg'}
        aria-label={name}
        onError={() => setFailed(true)}>
        <track kind="captions" src={media + '.vtt'} srcLang={currentLocale} label={localeConfigs[currentLocale].label} />
        <a href={media + '.mp4'}>{open}</a>
      </video>
      {onPlayCover && !failed && <WalkthroughCover media={media} onPlay={onPlayCover} />}
      {failed && <a className={styles.fallback} href={media + '.mp4'}>{open}</a>}
    </div>
  );
}

export default function SceneShowcase(): ReactNode {
  const media = useBaseUrl('/media/scenes');
  const history = useHistory();
  const demo = useHistorySelector(({location}) => new URLSearchParams(location.search).get('demo'));
  const scenes = sceneDescriptions();
  const active = scenes.find(scene => scene.id === demo);
  const [preview, setPreview] = useState<Scene>();
  const player = useRef<HTMLVideoElement>(null);
  const selected = useRef<HTMLButtonElement>(null);
  const playRequested = useRef(false);

  function play() {
    const video = player.current;
    if (!video) return;
    video.focus({preventScroll: true});
    video.scrollIntoView({block: 'nearest'});
    // Keep native controls available if the browser blocks playback.
    video.play().catch(() => video.focus({preventScroll: true}));
  }

  // Direct links and language changes select a project without starting audio.
  useEffect(() => {
    if (!active || !playRequested.current || !player.current) return;
    playRequested.current = false;
    play();
  }, [active?.id]);

  function selectDemo(id?: Scene) {
    setPreview(undefined);
    if (id && id === active?.id) {
      play();
      return;
    }
    if (!id) selected.current?.focus({preventScroll: true});
    playRequested.current = Boolean(id);
    const params = new URLSearchParams(history.location.search);
    if (id) params.set('demo', id);
    else params.delete('demo');
    history.replace({search: params.toString(), hash: '#example-projects'});
  }

  return (
    <div
      className={active ? styles.theater : styles.gallery}
      onKeyDown={event => {
        if (active && event.key === 'Escape' && !document.fullscreenElement) selectDemo();
      }}>
      {active && <DemoVideo key={active.id} id={active.id} name={active.name} videoRef={player} />}
      <div>
        {active && (
          <button className={styles.back} type="button" onClick={() => selectDemo()}>
            <svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="currentColor">
              <path d="M1 1h6v6H1zM9 1h6v6H9zM1 9h6v6H1zM9 9h6v6H9z"/>
            </svg>
            {translate({id: 'scene.back', message: 'All projects'})}
          </button>
        )}
        <ul className={styles.scenes}>
          {scenes.map(({id, name, duration, note}, index) => (
            <li key={id}>
              <button
                type="button"
                className={styles.scene}
                ref={id === active?.id ? selected : undefined}
                aria-pressed={id === active?.id}
                aria-label={translate({id: 'scene.play', message: 'Play {project}'}, {project: name})}
                aria-describedby={`question-${id}`}
                onPointerEnter={event => {
                  if (!active && canPreview(event.pointerType)) setPreview(id);
                }}
                onPointerLeave={() => setPreview(undefined)}
                onClick={() => selectDemo(id)}>
                <span className={styles.still}>
                  <SceneImage src={`${media}/${stillName(id)}.webp`} alt="" />
                  {preview === id && !active && <PreviewClip src={`${media}/${id}-preview.mp4`} />}
                  <PlayBadge duration={duration} />
                </span>
                <span className={styles.caption}>
                  <strong><span aria-hidden="true">0{index + 1}</span>{name}</strong>
                  <span className={styles.note} id={`question-${id}`}>{note}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}

export function SceneCase({scene, labelId, children}: {scene: Scene; labelId: string; children: ReactNode}): ReactNode {
  const src = useBaseUrl(`/media/scenes/${stillName(scene)}.webp`);
  const demo = useBaseUrl(`/?demo=${scene}#example-projects`);
  const {alt} = sceneDescriptions().find(description => description.id === scene)!;
  return (
    <section className={styles.case} aria-labelledby={labelId}>
      <div>
        <a className={styles.imageLink} href={src}>
          <SceneImage src={src} alt={alt} />
        </a>
        <Link className={styles.watch} href={demo}>
          {translate({id: 'scene.video.watch', message: 'Watch the demo'})} <span aria-hidden="true">→</span>
        </Link>
      </div>
      <div className={styles.caseText}>{children}</div>
    </section>
  );
}
