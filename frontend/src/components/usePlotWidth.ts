import { useLayoutEffect, useRef, useState } from 'preact/hooks';

/** Changing an SVG viewBox can also change its height. Defer that write until
 * after ResizeObserver delivery and ignore notifications for height alone. */
export function usePlotWidth() {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(850);
  useLayoutEffect(() => {
    let frame = 0;
    let measured = 0;
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.max(245, Math.round(entry.contentRect.width));
      if (next === measured) return;
      measured = next;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => setWidth(next));
    });
    if (ref.current) observer.observe(ref.current);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, []);
  return [ref, width] as const;
}
