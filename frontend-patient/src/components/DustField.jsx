import { useEffect, useRef } from 'react';

// Decorative "dust hologram": a slowly turning globe of dust with three orbit
// rings, loose motes, and a soft scan band. Purely visual — hidden from
// assistive tech, never takes a pointer event, and sits behind all content.

const FRAME_MS = 1000 / 30;
const MAX_PIXEL_RATIO = 1.5;
const TILT = 0.42; // radians the globe leans toward the viewer
const RING_TILTS = [0.18, -0.55, 0.95];

// Small seeded generator, so the field looks the same on every visit.
function seeded(seed) {
  let s = seed;
  return () => {
    s = (s * 16807) % 2147483647;
    return (s - 1) / 2147483646;
  };
}

export function makeParticles(count) {
  const random = seeded(7);
  return Array.from({ length: count }, (_, i) => {
    const slot = i % 10;
    const kind = slot < 5 ? 'globe' : slot < 8 ? 'ring' : 'mote';
    const ring = i % RING_TILTS.length;
    return {
      kind,
      ring,
      // Even spread over a sphere (globe) or around a circle (ring).
      latitude: Math.asin(random() * 2 - 1),
      angle: random() * Math.PI * 2,
      radius: kind === 'ring' ? 1.28 + ring * 0.19 + (random() - 0.5) * 0.035 : 1 + (random() - 0.5) * 0.05,
      speed: kind === 'ring' ? (ring % 2 ? -1 : 1) * (0.09 - ring * 0.02) : 0.11,
      x: random(),
      y: random(),
      drift: 0.008 + random() * 0.012,
      size: 1 + random() * 1.5,
      alpha: 0.35 + random() * 0.5,
    };
  });
}

export function drawField(ctx, particles, width, height, seconds, color) {
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = color;
  const narrow = width < 800;
  const cx = width * (narrow ? 0.5 : 0.76);
  const cy = height * (narrow ? 0.42 : 0.52);
  const R = Math.min(width * (narrow ? 0.34 : 0.17), height * 0.3);
  const cosT = Math.cos(TILT);
  const sinT = Math.sin(TILT);
  const scanY = ((seconds * 0.09) % 1.3 - 0.15) * height;
  const band = height * 0.06;

  for (const p of particles) {
    let x;
    let y;
    let depth = 0.5; // 0 far side, 1 near side
    if (p.kind === 'mote') {
      x = p.x * width + Math.sin(seconds * 0.3 + p.angle) * 12;
      y = ((((p.y - seconds * p.drift) % 1) + 1) % 1) * height;
    } else {
      const a = p.angle + seconds * p.speed;
      const flat = p.kind === 'globe' ? Math.cos(p.latitude) : 1;
      const px = Math.cos(a) * flat * p.radius;
      let py = p.kind === 'globe' ? Math.sin(p.latitude) * p.radius : 0;
      const pz = Math.sin(a) * flat * p.radius;
      if (p.kind === 'ring') py = px * Math.sin(RING_TILTS[p.ring]) * 0.45;
      const ty = py * cosT + pz * sinT;
      const tz = pz * cosT - py * sinT;
      x = cx + px * R;
      y = cy + ty * R;
      depth = Math.min(1, Math.max(0, (tz + 1.6) / 3.2));
    }
    if (x < 0 || x > width || y < 0 || y > height) continue;
    const scanned = Math.max(0, 1 - Math.abs(y - scanY) / band);
    ctx.globalAlpha = Math.min(1, p.alpha * (0.35 + depth * 0.9) + scanned * 0.45);
    const size = p.size * (0.7 + depth * 0.7) + scanned * 0.9;
    ctx.fillRect(x, y, size, size);
  }
  ctx.globalAlpha = 1;
}

export default function DustField() {
  const canvasRef = useRef(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    const ctx = window.CanvasRenderingContext2D ? canvas.getContext('2d') : null;
    if (!ctx) return undefined;

    const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const color = getComputedStyle(canvas).color;
    let particles = [];
    let width = 0;
    let height = 0;
    let frame = 0;
    let last = 0;

    const paint = (seconds) => drawField(ctx, particles, width, height, seconds, color);
    const resize = () => {
      width = canvas.clientWidth;
      height = canvas.clientHeight;
      const ratio = Math.min(window.devicePixelRatio || 1, MAX_PIXEL_RATIO);
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      particles = makeParticles(width < 800 ? 1400 : 3400);
      paint(0);
    };
    const loop = (now) => {
      frame = requestAnimationFrame(loop);
      // A little slack so a 60 Hz screen lands on every second frame.
      if (now - last < FRAME_MS - 4) return;
      last = now;
      paint(now / 1000);
    };

    resize();
    window.addEventListener('resize', resize);
    // requestAnimationFrame already stops in a hidden tab.
    if (!still) frame = requestAnimationFrame(loop);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('resize', resize);
    };
  }, []);

  return <canvas ref={canvasRef} className="dust-field" aria-hidden="true" data-testid="dust-field" />;
}
