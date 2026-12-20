import {useEffect, type ReactNode} from 'react';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useBrokenLinks from '@docusaurus/useBrokenLinks';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {useHistorySelector} from '@docusaurus/theme-common';
import CodeBlock from '@theme/CodeBlock';
import ReferenceLink from '@site/src/components/ReferenceLink';
import styles from './styles.module.css';

const core = 'run-a-comparison-with-core';
const desktop = 'desktop';
const deps = 'uv run --python 3.11 --with simcraft-worlds==0.2.0a1 --with mujoco==3.12.0';
const commands = {
  setup: `uv sync --python 3.11
uv run --python 3.11 optpilot --version`,
  unpack: `uv run --python 3.11 python -m zipfile -e wafer_fab-LOCALE-0.3.0.optpilot wafer-fab
FAB="$PWD/wafer-fab/project"`,
  folder: 'FAB="/path/to/Wafer Fab"',
  inspect: `${deps} \\
  python -m catalog.wafer_fab.first_steps "$FAB"`,
  register: `mkdir -p fresh-study/.optpilot
${deps} \\
  python -m catalog.wafer_fab.define "$FAB" fresh-study/.optpilot/experiments
uv run --python 3.11 optpilot definition graph --store fresh-study/.optpilot/experiments`,
  run: `${deps} \\
  python "$FAB/experiment.py" --project fresh-study \\
  --task wafer-fab-capacity-task --output fab-results.json`,
  decisions: `uv run --python 3.11 python - "$FAB" <<'PY'
import gzip
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]) / "experiments"
runs = json.loads((root / "capacity.json").read_text())["runs"]

def read(run, kind):
    path = root / "replays" / f"{run['evaluation']}.{kind}.gz"
    with gzip.open(path) as f:
        return json.load(f)["data"]

logs = {}
for run in runs:
    policy = run["policy"]
    rows = read(run, "log")["decisions"]
    logs[policy] = rows
    moves = read(run, "trace")["moves"]
    total = sum(m["dispatch"] <= 12 * 3600 for m in moves)
    choices = [d for d in rows if d["operation"] == "assign_oht"
               and d["at"] <= 12 * 3600
               and len(d["observation"]["options"]) > 1]
    print(policy, total, len(choices))

for n, (a, b) in enumerate(zip(logs["oldest"], logs["nearest"]), 1):
    if a["action"] != b["action"]:
        assert a["observation"] == b["observation"]
        print(n, a["at"], a["observation"]["lot"],
              a["action"]["choice"], b["action"]["choice"])
        break
PY`,
};

export function Command({name}: {name: keyof typeof commands}) {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  return <CodeBlock language="bash">{commands[name].replace('LOCALE', currentLocale)}</CodeBlock>;
}

function useDesktopPath() {
  return useHistorySelector(({location: {hash}}) => hash === '#desktop' || hash.startsWith('#desktop-'));
}

export function Path({name, children}: {name: 'core' | 'desktop'; children: ReactNode}) {
  const active = useDesktopPath() ? desktop : 'core';
  return <section className={styles.steps} aria-labelledby={name === desktop ? desktop : core}
    hidden={active !== name}>{children}</section>;
}

export function TrialLink({third = false}: {third?: boolean}) {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const file = third ? 'five-second.json' : 'comparison.json';
  return <a href={useBaseUrl('/media/demos/' + currentLocale + '/' + file)} download>{file}&nbsp;↓</a>;
}

export default function GettingStarted({children}: {children: ReactNode}) {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const zh = currentLocale === 'zh-CN';
  const onDesktop = useDesktopPath();
  // A direct link can target a heading hidden in the server-rendered Core view.
  useEffect(() => {
    const {hash} = window.location;
    if (onDesktop && hash.startsWith('#desktop-')) {
      document.getElementById(hash.slice(1))?.scrollIntoView({behavior: 'instant'});
    }
  }, [onDesktop]);
  const links = useBrokenLinks();
  links.collectAnchor(core);
  links.collectAnchor(desktop);
  return (
    <div className={styles.guide}>
      <div className={styles.mast}>
        <div>
          <h1>{zh ? '快速上手 OptPilot' : 'Get started with OptPilot'}</h1>
          <p>{zh
            ? '在晶圆厂仿真中，24 辆天车有 4 辆停运检修。派空闲最久的车，还是派预计最早到达取货点的车？用同一份生产计划，看看这两条规则何时做出不同选择。'
            : 'In the wafer fab simulation, four of 24 vehicles are out for maintenance. Dispatch the longest-idle vehicle or the one expected to arrive first? Run both rules on the same schedule and see when their choices differ.'}</p>
          <div className={styles.shortcuts}>
            <Link to="/#walkthrough">{zh ? '观看实录' : 'Watch walkthrough'} · 03:00</Link>
            <span>{zh ? '试算结果' : 'Trial data'} <TrialLink /></span>
          </div>
        </div>
        <img alt="" src={useBaseUrl('/media/scenes/wafer-fab.webp')} />
      </div>
      <nav className={styles.paths} aria-label={zh ? '选择上手方式' : 'Choose a guide'}>
        <Link id={core} to={'#' + core} aria-current={!onDesktop ? 'location' : undefined}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m4 5 7 7-7 7m9-1h7" /></svg>
          <strong>OptPilot Core</strong>
          <span>{zh ? '用 Python 比较派车规则' : 'Run the comparison in Python'}</span>
        </Link>
        <Link id={desktop} to="#desktop" aria-current={onDesktop ? 'location' : undefined}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M12 17v4m-5 0h10"/></svg>
          <strong>OptPilot Desktop</strong>
          <span>{zh ? '看回放，和智能体改规则' : 'Replay runs and test a rule with an agent'}</span>
        </Link>
      </nav>
      {children}
      <div className={styles.next}>
        <Link to="/#fab-example">{zh ? '查看六个核心对象' : 'Explore the six core objects'}</Link>
        <Link to="/docs/scenes">{zh ? '探索其他示例项目' : 'Explore other projects'}</Link>
        <ReferenceLink relativePath="definition-contracts/#starting-a-project">
          {zh ? '创建自己的项目（英文）' : 'Start your own project'} ↗
        </ReferenceLink>
      </div>
    </div>
  );
}

export function Results() {
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const zh = currentLocale === 'zh-CN';
  return (
    <div className={styles.results}>
      <table>
        <thead>
          <tr>
            <th>{zh ? '派车规则' : 'Dispatch rule'}</th>
            <th>{zh ? '12 小时完工' : 'Lots in 12 h'}</th>
            <th>{zh ? '末批出站' : 'Last lot exits'}</th>
          </tr>
        </thead>
        <tbody>
          <tr><td>{zh ? '空闲最久' : 'Longest idle'}</td><td>95</td><td>31:59:14</td></tr>
          <tr><td>{zh ? '预计最早到达' : 'Earliest pickup'}</td><td>95</td><td>31:04:22</td></tr>
        </tbody>
      </table>
      <p>{zh ? '完工批数包含开班时已在制、交班前走完模拟工艺段的批次。末批出站时间从开班起算，按时、分、秒显示。'
        : 'The count includes lots already in process that finish the modeled steps by shift change. Times show elapsed hours, minutes and seconds from the start of the shift.'}</p>
    </div>
  );
}
