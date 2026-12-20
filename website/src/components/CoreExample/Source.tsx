import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Translate from '@docusaurus/Translate';
import CodeBlock from '@theme/CodeBlock';

export const kinds = [
  'EnvironmentInterface', 'Environment', 'Task', 'TaskInstance', 'Candidate', 'Evaluation',
] as const;
export type Kind = typeof kinds[number];

function useSource(): string {
  return String(useDocusaurusContext().siteConfig.customFields!.fabSource);
}

export function FirstSteps() {
  const {siteConfig} = useDocusaurusContext();
  return <CodeBlock language="python">{String(siteConfig.customFields!.fabFirstSteps)}</CodeBlock>;
}

// Each excerpt shows the imports needed to identify the public API and the
// example's local helpers. The complete script defines those helpers in place.
const helpers: Record<Kind, string> = {
  EnvironmentInterface: '',
  Environment: 'document',
  Task: 'decision, document',
  TaskInstance: 'document',
  Candidate: 'document, identity, program',
  Evaluation: 'document, program',
};

export function DefinitionCode({kind}: {kind: Kind}) {
  const source = useSource();
  const start = '    # ' + kind + '\n';
  const first = source.indexOf(start);
  const last = source.indexOf('    # End ' + kind + '\n', first + start.length);
  if (first < 0 || last < 0) throw new Error('Missing Wafer Fab source for ' + kind);
  const code = source.slice(first + start.length, last).trimEnd().replace(/^    /gm, '');
  const imports = [
    ...(kind === 'EnvironmentInterface' ? ['from optpilot import simcraft'] : []),
    'from optpilot.definition_store import register_definition',
    ...(helpers[kind] ? ['from catalog.wafer_fab.define import ' + helpers[kind]] : []),
  ];
  return <CodeBlock language="python">{imports.join('\n') + '\n\n' + code}</CodeBlock>;
}

export default function FullSource() {
  const source = useSource();
  return (
    <details data-core-source>
      <summary><Translate id="core.source">View the definition script</Translate> · define.py</summary>
      <p><Translate id="core.shared">register_definition saves the definition in store and returns its version ID in ref. The helpers in catalog come from this example. The full script below sets up the other variables.</Translate></p>
      <CodeBlock language="python">{source}</CodeBlock>
    </details>
  );
}
