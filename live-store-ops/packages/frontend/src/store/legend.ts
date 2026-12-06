/** Colour modes and legends for the 3D floor (kept apart from three.js so it can load lazily). */
export type ColorMode = 'status' | 'rev' | 'dos';

export const LEGENDS: Record<ColorMode, [string, string][]> = {
  status: [['#d7263d', 'Empty'], ['#f08c00', 'Running low'], ['#7b5cff', 'Needs a check'], ['#5fae86', 'Stocked']],
  dos: [['#d7263d', 'Empty now'], ['#f08c00', 'Empty within 2 days'], ['#f6c445', 'Within a week'], ['#2f9e6e', 'Plenty']],
  rev: [['#e4572e', 'Slow sellers'], ['#f6c445', 'Average'], ['#2f9e6e', 'Best sellers']],
};

