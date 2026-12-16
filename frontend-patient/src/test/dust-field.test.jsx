import { afterEach, describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import DustField, { drawField, makeParticles } from '../components/DustField.jsx';

const fakeContext = () => ({ clearRect: vi.fn(), fillRect: vi.fn(), setTransform: vi.fn() });

function withCanvas({ reducedMotion = false } = {}) {
  const ctx = fakeContext();
  vi.stubGlobal('CanvasRenderingContext2D', class {});
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(ctx);
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(600);
  vi.stubGlobal('matchMedia', () => ({ matches: reducedMotion }));
  const frames = [];
  vi.stubGlobal('requestAnimationFrame', vi.fn((cb) => frames.push(cb)));
  vi.stubGlobal('cancelAnimationFrame', vi.fn());
  return { ctx, frames };
}

afterEach(() => vi.unstubAllGlobals());

describe('dust hologram background', () => {
  it('is hidden from assistive technology', () => {
    const { getByTestId } = render(<DustField />);
    expect(getByTestId('dust-field')).toHaveAttribute('aria-hidden', 'true');
  });

  it('draws one still frame and never animates under reduced motion', () => {
    const { ctx } = withCanvas({ reducedMotion: true });
    render(<DustField />);
    expect(ctx.clearRect).toHaveBeenCalledTimes(1);
    expect(ctx.fillRect).toHaveBeenCalled();
    expect(requestAnimationFrame).not.toHaveBeenCalled();
  });

  it('animates at about 30 frames a second on a 60 Hz screen and stops on unmount', () => {
    const { ctx, frames } = withCanvas();
    const { unmount } = render(<DustField />);
    for (let i = 1; i <= 60; i += 1) frames[frames.length - 1](i * (1000 / 60));
    const painted = ctx.clearRect.mock.calls.length - 1; // minus the first still frame
    expect(painted).toBeGreaterThanOrEqual(24);
    expect(painted).toBeLessThanOrEqual(31);
    unmount();
    expect(cancelAnimationFrame).toHaveBeenCalled();
  });

  it('keeps every particle it draws inside the screen', () => {
    const ctx = fakeContext();
    drawField(ctx, makeParticles(400), 390, 844, 12.5, 'purple');
    for (const [x, y] of ctx.fillRect.mock.calls) {
      expect(x).toBeGreaterThanOrEqual(0);
      expect(x).toBeLessThanOrEqual(390);
      expect(y).toBeGreaterThanOrEqual(0);
      expect(y).toBeLessThanOrEqual(844);
    }
  });
});
