// Keep each drawing in the homepage itself. The SVG tint must never load on its own.
import power from '!!url-loader!@site/static/media/systems/power.webp';
import care from '!!url-loader!@site/static/media/systems/care.webp';
import transit from '!!url-loader!@site/static/media/systems/transit.webp';
import supply from '!!url-loader!@site/static/media/systems/supply.webp';
import styles from './styles.module.css';

// Each wash follows a physical surface in its 640 × 360 drawing. Keep the
// linework above it so the hatching, seams and window frames stay visible.
const lines = {power, care, transit, supply};
const washes = {
  power: (
    <>
      <path opacity=".30" d="M135 245l32-4 102 11v58H135Z" />
      <path opacity=".60" d="M368 230l38 3 19 26-39-2zm41 4 40 3 18 25-39-2zm44 4 38 3 18 23-39-2zm41 4 35 3 18 21-35-2z" />
    </>
  ),
  care: (
    <>
      <path opacity=".26" d="M102 201l41-16v10l-41 15zm48-5 129-35v14l-129 33zm283-26 175 40v10l-175-37z" />
      <path opacity=".78" d="M371 120l10 3v9l9 3v10l-9-3v10l-10-3v-10l-9-3v-10l9 3z" />
      <path opacity=".52" d="M433 301h33l-3 5h-30zm37-3 66-2v5l-66 2z" />
    </>
  ),
  transit: (
    <>
      <path opacity=".24" d="M290 151q6-19 18-23l123-29q33-6 40 27l-177 34q-5-1-4-9Z" />
      <path opacity=".68" d="M292 148l6-12 6-3-3 12zm18-14 20-5-1 10-20 5zm25-6 16-4v10l-17 4zm20-5 18-4v10l-19 4zm25-6 20-5v11l-21 4zm24-6 21-5v11l-21 4zm27-5 6-1 7 10-13 1zm13-7q17 0 23 14l-16-3Z" />
      <path opacity=".6" d="M290 152l180-35 1 5-181 34Z" />
    </>
  ),
  supply: (
    <>
      <path opacity=".48" d="M135 224l19-3 13 1v29l-32 1zm51-7 26-3 12 1v15l-38 2zm28 15 26-2 5 1v15l-31 2zm34-4 23-3 15 1v27l-38 2z" />
      <path opacity=".25" d="M29 272l218-3 17-10 127-5q-30 35-33 57l-311-10Z" />
      <g opacity=".68">
        <circle cx="130" cy="112" r="6" /><circle cx="204" cy="176" r="6" />
        <circle cx="319" cy="88" r="6" /><circle cx="387" cy="139" r="6" />
        <circle cx="523" cy="112" r="6" /><circle cx="559" cy="194" r="6" />
      </g>
    </>
  ),
};

export default function IndustrySketch({name}: {name: keyof typeof washes}) {
  return (
    <span className={styles.scene}>
      <svg viewBox="0 0 640 360" aria-hidden="true" focusable="false">{washes[name]}</svg>
      <img src={lines[name]} alt="" width={640} height={360} />
    </span>
  );
}
