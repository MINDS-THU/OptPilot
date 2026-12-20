import {useState, type ReactNode} from 'react';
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
      note: translate({id: 'scene.fab.note', message: 'Follow a wafer lot between tools. See how dispatch and batching affect the time it spends waiting.'}),
    },
    {
      id: 'automated-lab',
      name: translate({id: 'scene.lab.name', message: 'Automated Chemistry Lab'}),
      alt: translate({id: 'scene.lab.alt', message: 'Instrument stations, robot arms and mobile carriers in the three-dimensional laboratory view'}),
      note: translate({id: 'scene.lab.note', message: 'Compare how robot handoffs and the order of experiments affect the samples finished by the end of a shift.'}),
    },
    {
      id: 'three-floor-factory',
      name: translate({id: 'scene.asteria.name', message: 'Three-floor Machining & Assembly Plant'}),
      alt: translate({id: 'scene.asteria.alt', message: 'Cutaway of the three-floor plant showing machining and logistics floors'}),
      note: translate({id: 'scene.asteria.note', message: 'Follow a load upstairs. See how incoming materials and finished orders compete for the same lifts.'}),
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

export function DemoVideo({id, name}: {id: Scene | 'walkthrough'; name: string}): ReactNode {
  const {i18n: {currentLocale, localeConfigs}} = useDocusaurusContext();
  const media = useBaseUrl(`/media/demos/${currentLocale}/${id}`);
  const [failed, setFailed] = useState(false);
  const open = translate({id: 'scene.video.open', message: 'Open video file'});
  return (
    <div className={styles.player}>
      <video
        controls
        playsInline
        preload="none"
        src={media + '.mp4'}
        poster={media + '.jpg'}
        aria-label={name}
        onError={() => setFailed(true)}>
        <track kind="captions" src={media + '.vtt'} srcLang={currentLocale} label={localeConfigs[currentLocale].label} />
        <a href={media + '.mp4'}>{open}</a>
      </video>
      {failed && <a className={styles.fallback} href={media + '.mp4'}>{open}</a>}
    </div>
  );
}

export default function SceneShowcase(): ReactNode {
  const media = useBaseUrl('/media/scenes');
  const history = useHistory();
  const demo = useHistorySelector(({location}) => new URLSearchParams(location.search).get('demo'));
  function selectDemo(id: Scene) {
    const params = new URLSearchParams(history.location.search);
    params.set('demo', id);
    history.replace({search: params.toString(), hash: '#example-projects'});
  }
  const scenes = sceneDescriptions();
  const active = scenes.find(scene => scene.id === demo) ?? scenes[0];
  return (
    <div className={styles.demos}>
      <DemoVideo key={active.id} id={active.id} name={active.name} />
      <ul className={styles.scenes}>
        {scenes.map(({id, name, note}) => (
          <li key={id}>
            <button
              type="button"
              className={styles.scene}
              aria-pressed={id === active.id}
              onClick={() => selectDemo(id)}>
              <SceneImage src={`${media}/${stillName(id)}.webp`} alt="" />
              <span>
                <strong>{name}</strong>
                <span className={styles.note}>{note}</span>
              </span>
            </button>
          </li>
        ))}
      </ul>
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
