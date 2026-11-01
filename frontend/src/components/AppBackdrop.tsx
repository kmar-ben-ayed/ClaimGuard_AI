import '../styles/backdrop.css';

/* The workspace's health-tech backdrop, behind every page: a fine "graph paper" dot grid and a
   heartbeat (ECG) trace with a pulse travelling along it. It sits above the atmosphere's soft
   glows (atmosphere.css) and below all content, takes no clicks, and is still under
   prefers-reduced-motion. */

// One heartbeat: baseline, P wave, QRS spike, T wave, baseline. Repeated across the width.
function beat(x: number): string {
  return [
    `L${x + 40} 60`,
    `Q${x + 52} 50 ${x + 64} 60`,
    `L${x + 80} 60`,
    `L${x + 88} 68`,
    `L${x + 98} 14`,
    `L${x + 108} 86`,
    `L${x + 116} 60`,
    `L${x + 140} 60`,
    `Q${x + 158} 42 ${x + 176} 60`,
    `L${x + 240} 60`,
  ].join(' ');
}

const BEAT_WIDTH = 240;
const BEATS = 8;
const ECG_PATH = `M0 60 ${Array.from({ length: BEATS }, (_, i) => beat(i * BEAT_WIDTH)).join(' ')}`;
const WIDTH = BEAT_WIDTH * BEATS;

export default function AppBackdrop() {
  return (
    <div className="app-backdrop" aria-hidden="true">
      <span className="app-backdrop-grid" />
      <svg className="app-backdrop-ecg" viewBox={`0 0 ${WIDTH} 100`} preserveAspectRatio="none">
        <path className="ecg-base" d={ECG_PATH} vectorEffect="non-scaling-stroke" />
        <path className="ecg-glow" d={ECG_PATH} pathLength={1000} vectorEffect="non-scaling-stroke" />
        <path className="ecg-pulse" d={ECG_PATH} pathLength={1000} vectorEffect="non-scaling-stroke" />
      </svg>
    </div>
  );
}
