export type Usage = { id: string; label: string; rss: number; filter: string };
export type Tile = Usage & { x: number; y: number; width: number; height: number };

// Recursively split near half of the area, along the longest axis.
export function tiles(entries: Usage[], width: number, height: number): Tile[] {
  const items = entries.filter((e) => Number.isFinite(e.rss) && e.rss > 0).sort((a, b) => b.rss - a.rss);
  const result: Tile[] = [];
  function split(rows: Usage[], x: number, y: number, w: number, h: number) {
    if (!rows.length) return;
    if (rows.length === 1) {
      result.push({ ...rows[0], x, y, width: w, height: h });
      return;
    }
    const total = rows.reduce((sum, row) => sum + row.rss, 0);
    let part = rows[0].rss;
    let cut = 1;
    while (cut < rows.length - 1 && part + rows[cut].rss / 2 < total / 2) {
      part += rows[cut++].rss;
    }
    const ratio = part / total;
    const dx = w >= h ? w * ratio : 0;
    const dy = w >= h ? 0 : h * ratio;
    split(rows.slice(0, cut), x, y, dx || w, dy || h);
    split(rows.slice(cut), x + dx, y + dy, w - dx, h - dy);
  }
  split(items, 0, 0, width, height);
  return result;
}
