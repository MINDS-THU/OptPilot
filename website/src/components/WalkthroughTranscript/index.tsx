import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Translate from '@docusaurus/Translate';
import dialogue from './dialogue.json';
import styles from './styles.module.css';

export default function WalkthroughTranscript() {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const turns = currentLocale === 'zh-CN' ? dialogue['zh-CN'] : dialogue.en;
  const base = useBaseUrl(`/media/demos/${currentLocale}/`);
  return (
    <details className={styles.transcript}>
      <summary><Translate id="home.walkthrough.transcript">Read excerpts from all five exchanges</Translate></summary>
      {turns.map(({user, agent}) => (
        <dl key={user}>
          <dt><Translate id="home.walkthrough.user">Operator</Translate></dt>
          <dd>{user}</dd>
          <dt>Codex</dt>
          <dd>{agent}</dd>
        </dl>
      ))}
      <div className={styles.files}>
        <a href={base + 'conversation.md'} download><Translate id="home.walkthrough.full">Download both conversations (Markdown)</Translate> ↓</a>
        <a href={base + 'comparison.json'}><Translate id="home.walkthrough.results">Compare the original rules (JSON)</Translate> ↗</a>
        <a href={base + 'five-second.json'}><Translate id="home.walkthrough.newTrial">Five-second window trial (JSON)</Translate> ↗</a>
      </div>
    </details>
  );
}
