import type {ReactNode} from 'react';
import styles from './styles.module.css';

// All four drawings share a baseline, stroke weights and the site's theme colors.
function Drawing({children}: {children: ReactNode}) {
  return (
    <svg className={styles.drawing} viewBox="0 0 176 90" aria-hidden="true"
      fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinejoin="round" strokeLinecap="round">
      {children}
    </svg>
  );
}

const paper = 'var(--paper)';
const wash = 'var(--wash)';
const ink = 'var(--accent)';
const tint = 'var(--tint)';

export function Agents() {
  return (
    <Drawing>
      <g stroke={ink}>
        <path d="M43 30H53Q58 30 58 35V42H72M104 42H118V30Q118 25 123 25H135M33 64H56Q61 64 61 59V53H79M96 53H113V66H135"/>
        <path d="M88 27V10H56M88 67V80H120" strokeDasharray="3 4"/>
        <circle cx="55" cy="10" r="2.6" fill={wash}/><circle cx="122" cy="80" r="2.6" fill={wash}/>
      </g>
      <g fill={paper}>
        <rect x="9" y="16" width="35" height="25" rx="4"/>
        <rect x="133" y="11" width="34" height="27" rx="4"/>
        <rect x="133" y="53" width="34" height="24" rx="4"/>
        <path d="M16 57v15c0 8 26 8 26 0V57Z" fill={wash}/>
        <ellipse cx="29" cy="57" rx="13" ry="4.8"/>
      </g>
      <path d="M16 62c0 7 26 7 26 0M16 67c0 7 26 7 26 0M9 23h35" strokeWidth="1.1"/>
      <g stroke={ink} strokeWidth="1.9">
        <path d="m17 31 4 3 7-7M31 29h6M31 34h4M145 60l-5 5 5 5M155 60l5 5-5 5M152 59l-4 12"/>
        <circle cx="148" cy="23" r="6" fill={wash}/><path d="m153 28 6 5"/>
      </g>
      <g stroke={ink} strokeWidth="1.35">
        <path d="m64 55 24-13 24 13v5L88 73 64 60Z" fill={paper}/>
        <path d="m64 55 24 13 24-13M88 68v5"/>
        <path d="m64 46 24-13 24 13v5L88 64 64 51Z" fill={tint}/>
        <path d="m64 46 24 13 24-13M88 59v5"/>
        <path d="m64 37 24-13 24 13v5L88 55 64 42Z" fill={paper}/>
        <path d="m64 37 24 13 24-13M88 50v5"/>
        <path d="m74 37 14-7 14 7-14 7Z" fill={wash}/>
      </g>
      <circle cx="88" cy="37" r="2" stroke={ink} fill={ink}/>
    </Drawing>
  );
}

function Arm({x, y}: {x: number; y: number}) {
  return (
    <g transform={`translate(${x} ${y})`}>
      <path d="M0 65h38l-3-9H4Z" fill={wash}/>
      <rect x="8" y="47" width="22" height="9" fill={paper} rx="2"/>
      <path d="m12 37 24-29 11 9-21 29Z" fill={paper}/>
      <path d="m21 35 16-20" stroke={tint} strokeWidth="4"/>
      <path d="m43 5 30 14-4 11-32-10Z" fill={wash}/>
      <path d="M46 11 65 20M66 25l4 14 7-1-1-15" fill={paper}/>
      <circle cx="19" cy="41" r="10" fill={paper}/><circle cx="19" cy="41" r="5" fill={tint}/>
      <circle cx="40" cy="13" r="9" fill={paper}/><circle cx="40" cy="13" r="4.2" fill={wash}/>
      <circle cx="71" cy="24" r="6.5" fill={paper}/><circle cx="71" cy="24" r="2.7" fill={tint}/>
      <path d="M68 38h11v4H68Z" fill={tint}/>
    </g>
  );
}

export function Discovery() {
  return (
    <Drawing>
      <path d="M5 78h166M15 82h66m23 0h53" strokeWidth="1"/>
      <Arm x={9} y={13}/>
      <path d="M80 55v7l2 3 2-3v-7" fill={paper}/>
      <path d="M82 67v2" stroke={ink} strokeWidth="2"/>
      <g fill={paper}>
        <rect x="104" y="11" width="57" height="37" rx="3"/>
        <path d="M110 16v26h45M114 35l10-9 9 4 8-8 10 2" stroke={ink}/>
        {[114,124,133,141,151].map((x,i)=><circle key={x} cx={x} cy={[35,26,30,22,24][i]} r="2.2" fill={tint}/>)}
        <path d="M130 48v7m5-7v7m-14 0h22"/>
      </g>
      <g strokeWidth="1.1">
        {[55,67,79,91,103].map(x=><g key={x}>
          <path d={`M${x} 61v13q3.5 6 7 0V61Z`} fill={paper}/>
          <path d={`M${x-1} 61h9`}/>
          <path d={`M${x+1} 69h5v5q-2.5 4-5 0Z`} fill={tint} stroke="none"/>
        </g>)}
        <path d="M51 78V66h63v12M52 72h61"/>
      </g>
      <path d="M142 50h11m-9 0v10l-10 14q-1 4 4 4h19q5 0 4-4l-10-14V50" fill={paper}/>
      <path d="m141 68 13-1 5 8h-23Z" fill={tint} stroke="none"/>
      <path d="M145 63h3m-5 3h3" stroke={ink} strokeWidth="1"/>
    </Drawing>
  );
}

export function Manufacturing() {
  return (
    <Drawing>
      <path d="M4 78h168M23 82h44m6 0h90" strokeWidth="1"/>
      <path d="M10 77V29L36 14v15l26-15v15l26-15v63Z" fill={paper}/>
      <path d="M12 32h73M12 36h73M10 74h76M17 30l16-10v10m10 0 16-10v10m10 0 16-10v10" fill={wash} strokeWidth="1"/>
      <path d="M17 42h17v9H17zm23 0h17v9H40zm23 0h17v9H63z" fill={tint}/>
      <path d="M25 42v9m23-9v9m23-9v9M17 46h17m6 0h17m6 0h17" strokeWidth=".95"/>
      <path d="M17 78V57h23v21M20 60h17v18H20ZM48 60h31v8H48Z" fill={wash}/>
      <path d="M20 64h17m-17 4h17m-17 4h17M56 60v8m8-8v8m8-8v8" strokeWidth=".95"/>
      <g transform="translate(174 0) scale(-1 1)">
        <Arm x={8} y={5}/>
        <path d="M72 47v4l-6 4v5m10-13v4l6 4v5"/>
      </g>
      <rect x="46" y="66" width="122" height="12" rx="6" fill={paper}/>
      {Array.from({length:11},(_,i)=><circle key={i} cx={53+10.8*i} cy="72" r="3" fill={wash} strokeWidth="1.1"/>)}
      {[55,89,119].map(x=><g key={x}>
        <rect x={x} y="54" width="19" height="12" fill={paper}/>
        <rect x={x+7} y="54" width="5" height="6" fill={tint} strokeWidth="1"/>
      </g>)}
    </Drawing>
  );
}

export function Power() {
  return (
    <Drawing>
      <path d="M4 78h168M24 82h38m8 0h70" strokeWidth="1"/>
      <path d="M5 28q15 9 21-1m30 0q26 17 54 11M5 43q10 5 15-2m42 0q31 13 61 1" strokeWidth="1" opacity=".7"/>
      <path d="m21 78 13-37 3-21 4-13 4 13 3 21 13 37M36 21l-12 6h34l-12-6m-12 13-14 7h42l-14-7" fill={paper}/>
      <path d="m37 20 9 7-12 14 18 11-27 15 33 10M45 20l-9 7 12 14-18 11 27 15-33 10M31 52h20M26 67h30M24 28v4m34-4v4M20 42v4m42-4v4" strokeWidth="1.05"/>
      <path d="M36 21h10m-12 13h14" stroke={ink} strokeWidth="2"/>
      <path d="m131 78 2-51h3l2 51Z" fill={paper}/>
      <g fill={wash} strokeWidth="1.15">
        <path d="m134 27-18-16-6-4 10 13 12 9ZM135 27l21-7 7-1-13 7-15 4ZM133 28l-2 17-3 10-1-14 4-14Z"/>
        <circle cx="134" cy="28" r="3.6" fill={tint}/>
      </g>
      <path d="M65 78v-9m39 9v-9m22 9v-9m26 9v-9"/>
      {[61,110].map(x=><g key={x}>
        <path d={`M${x} 71l9-17h43l-9 17Z`} fill={tint}/>
        <path d={`M${x+5} 62h42m-22-8-9 17m22-17-9 17m-9-17-9 17`} stroke={paper} strokeWidth="1.15"/>
      </g>)}
    </Drawing>
  );
}
