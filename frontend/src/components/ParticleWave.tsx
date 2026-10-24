import { useEffect, useRef } from 'react';
import {
  AdditiveBlending,
  BufferAttribute,
  BufferGeometry,
  CanvasTexture,
  Color,
  PerspectiveCamera,
  Points,
  PointsMaterial,
  Scene,
  WebGLRenderer,
} from 'three';

// ── Particle wave ──────────────────────────────────────────────────────────
// A field of glowing points that swells while the AI is writing and settles to
// a slow drift once it is done. Decorative: hidden from assistive technology,
// and still (one frame) when the reader prefers reduced motion.

const COLS = 140;
const ROWS = 16;
const WIDTH = 16;
const DEPTH = 2.4;

function dotTexture(): CanvasTexture {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 64;
  const context = canvas.getContext('2d')!;
  const gradient = context.createRadialGradient(32, 32, 0, 32, 32, 32);
  gradient.addColorStop(0, 'rgba(255,255,255,1)');
  gradient.addColorStop(0.35, 'rgba(255,255,255,0.5)');
  gradient.addColorStop(1, 'rgba(255,255,255,0)');
  context.fillStyle = gradient;
  context.fillRect(0, 0, 64, 64);
  return new CanvasTexture(canvas);
}

export default function ParticleWave({ active, className = '' }: { active: boolean; className?: string }) {
  const host = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const energyTarget = useRef(active ? 1 : 0.14);
  energyTarget.current = active ? 1 : 0.14;

  useEffect(() => {
    const element = host.current;
    const surface = canvas.current;
    if (!element || !surface) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    let renderer: WebGLRenderer;
    try {
      renderer = new WebGLRenderer({ canvas: surface, antialias: true, alpha: true });
    } catch {
      return; // no WebGL: the card simply has no wave
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    const scene = new Scene();
    const camera = new PerspectiveCamera(30, 1, 0.1, 100);
    camera.position.set(0, 1.9, 8.2);
    camera.lookAt(0, 0, 0);

    const count = COLS * ROWS;
    const positions = new Float32Array(count * 3);
    const colors = new Float32Array(count * 3);
    const base = new Float32Array(count * 2);
    const teal = new Color('#67E8F9');
    const indigo = new Color('#818CF8');
    const amber = new Color('#FBBF24');
    const mix = new Color();
    for (let row = 0, i = 0; row < ROWS; row++) {
      for (let col = 0; col < COLS; col++, i++) {
        const x = (col / (COLS - 1) - 0.5) * WIDTH;
        const z = (row / (ROWS - 1) - 0.5) * DEPTH;
        base[i * 2] = x;
        base[i * 2 + 1] = z;
        positions[i * 3] = x;
        positions[i * 3 + 2] = z;
        const t = col / (COLS - 1);
        mix.copy(teal).lerp(t < 0.5 ? indigo : amber, Math.abs(t - 0.5) * 1.3);
        const fade = 0.4 + 0.6 * (1 - Math.abs(row / (ROWS - 1) - 0.5) * 2);
        colors[i * 3] = mix.r * fade;
        colors[i * 3 + 1] = mix.g * fade;
        colors[i * 3 + 2] = mix.b * fade;
      }
    }
    const geometry = new BufferGeometry();
    geometry.setAttribute('position', new BufferAttribute(positions, 3));
    geometry.setAttribute('color', new BufferAttribute(colors, 3));
    const texture = dotTexture();
    const material = new PointsMaterial({ size: 0.075, map: texture, vertexColors: true, transparent: true, depthWrite: false, blending: AdditiveBlending });
    scene.add(new Points(geometry, material));

    const resize = () => {
      const { clientWidth: width, clientHeight: height } = element;
      if (!width || !height) return;
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      if (reduce) renderer.render(scene, camera);
    };
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    resize();

    let energy = energyTarget.current;
    let frame = 0;
    const draw = (now: number) => {
      energy += (energyTarget.current - energy) * 0.04;
      const t = now * 0.001;
      for (let i = 0; i < count; i++) {
        const x = base[i * 2];
        const z = base[i * 2 + 1];
        const envelope = Math.exp(-Math.pow(x / 6.5, 2));
        const speech = Math.sin(x * 1.3 - t * 3.1) * 0.55 + Math.sin(x * 2.7 + t * 4.3 + z * 1.6) * 0.28 + Math.sin(x * 0.6 - t * 1.2) * 0.35;
        positions[i * 3 + 1] = (speech * energy * 1.05 + Math.sin(x * 0.8 + t * 0.6 + z) * 0.12) * envelope;
      }
      geometry.attributes.position.needsUpdate = true;
      renderer.render(scene, camera);
      if (!reduce) frame = requestAnimationFrame(draw);
    };
    frame = requestAnimationFrame(draw);

    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      geometry.dispose();
      material.dispose();
      texture.dispose();
      renderer.dispose();
    };
  }, []);

  return (
    <div ref={host} className={`particle-wave ${className}`} aria-hidden="true">
      <canvas ref={canvas} />
    </div>
  );
}
