/**
 * Store rules shared by the frontend and the seed preview.
 *
 * Everything here mirrors prototype.html: the synthetic store generator, the
 * shelf status rules, dollars at risk, and the "Better spots" swap
 * suggestions. All data is SYNTHETIC: invented brands and products, generated
 * from a fixed random seed. No real company data.
 */

/** [department, demand lift, min price, max price, product names] */
export const DEPTS: ReadonlyArray<readonly [string, number, number, number, readonly string[]]> = [
  ['Bakery', 0.9, 2.5, 6, ['Sandwich Bread', 'Bagels', 'Tortillas', 'Muffins', 'Croissants', 'Dinner Rolls', 'Pita', 'Brioche Buns']],
  ['Breakfast', 1, 3, 8, ['Oat Cereal', 'Granola', 'Instant Oatmeal', 'Pancake Mix', 'Maple Syrup', 'Peanut Butter', 'Strawberry Jam', 'Honey']],
  ['Pantry', 0.8, 1, 4.5, ['Canned Tomatoes', 'Black Beans', 'Chicken Broth', 'Tuna', 'Chickpeas', 'Tomato Soup', 'Coconut Milk', 'Jasmine Rice']],
  ['Snacks', 1.45, 2.5, 6.5, ['Potato Chips', 'Tortilla Chips', 'Pretzels', 'Popcorn', 'Crackers', 'Cookies', 'Granola Bars', 'Mixed Nuts']],
  ['Beverages', 1.5, 1.5, 9, ['Sparkling Water', 'Cola 12 pk', 'Orange Juice', 'Cold Brew', 'Sports Drink', 'Iced Tea', 'Energy Drink', 'Kombucha']],
  ['Dairy', 1.35, 2, 7, ['Whole Milk', 'Oat Milk', 'Greek Yogurt', 'Cheddar', 'Butter', 'Eggs 12 ct', 'Cream Cheese', 'Mozzarella']],
  ['Frozen', 1.1, 3, 9, ['Frozen Pizza', 'Ice Cream', 'Frozen Veggies', 'Waffles', 'Chicken Nuggets', 'Burritos', 'Fries', 'Dumplings']],
  ['Household', 0.7, 3.5, 18, ['Paper Towels', 'Toilet Paper', 'Dish Soap', 'Laundry Pods', 'Trash Bags', 'Sponges', 'Cleaner Spray', 'Foil']],
  ['Personal Care', 0.65, 3, 12, ['Shampoo', 'Conditioner', 'Body Wash', 'Toothpaste', 'Deodorant', 'Hand Soap', 'Lotion', 'Razors']],
  ['Baby & Pet', 0.6, 4, 32, ['Diapers', 'Baby Wipes', 'Baby Food', 'Dog Food', 'Cat Food', 'Cat Litter', 'Dog Treats', 'Formula']],
];
export const BRANDS = ['Northside', 'Greenfield', 'Harbor & Co', 'Sunny Acres', 'Bluepeak', 'Maple Lane', 'Crisp Valley', 'Riverbend'];
/** Sales lift by shelf level (eye level sells best). */
export const LL: Record<number, number> = { 1: 0.55, 2: 0.85, 3: 1.45, 4: 1.2, 5: 0.6 };
export const LVL: Record<number, string> = { 1: 'Bottom', 2: 'Lower', 3: 'Eye level', 4: 'Reach', 5: 'Top' };
export const NA = DEPTS.length;
export const NB = 10;
export const NL = 5;
export const STORE_NAME_DEFAULT = 'Northside Market #12';

export type ShelfStatus = 'oos' | 'low' | 'phantom' | 'ok';
export const ST: Record<ShelfStatus | 'order', string> = {
  oos: 'Empty',
  low: 'Running low',
  phantom: 'Needs a check',
  ok: 'Stocked',
  order: 'Ordered from warehouse',
};

/** The shape the UI and rules work with (one per shelf). */
export interface Slot {
  /** Index 0..999, stable order by aisle, side, bay, level. */
  i: number;
  /** Database row id (UUID); empty in generated, not-yet-saved data. */
  rowId: string;
  code: string;
  aisle: number;
  /** 0 = left, 1 = right. */
  side: 0 | 1;
  bay: number;
  level: number;
  dept: string;
  sku: string;
  name: string;
  price: number;
  avg: number;
  cap: number;
  on: number;
  back: number;
  phantom: boolean;
  rev: number;
}

export const shelfCode = (aisle: number, side: 0 | 1, bay: number, level: number) =>
  `A${String(aisle).padStart(2, '0')}-${side ? 'R' : 'L'}-${String(bay).padStart(2, '0')}-${level}`;

export function status(s: Pick<Slot, 'phantom' | 'on' | 'avg' | 'cap'>): ShelfStatus {
  if (s.phantom) return 'phantom';
  if (s.on === 0) return 'oos';
  if (s.on / Math.max(s.avg, 0.01) < 1.5 || s.on / s.cap < 0.2) return 'low';
  return 'ok';
}

/** Dollars of sales at risk per day for a shelf. */
export function risk(s: Slot): number {
  const st = status(s);
  if (st === 'oos' || st === 'phantom') return s.avg * s.price;
  if (st === 'low') return s.avg * s.price * 0.5;
  return 0;
}

export interface SwapSuggestion {
  fast: Slot;
  slow: Slot;
  gain: number;
  key: string;
}

/** Best sellers stuck low/high vs slow sellers at eye level, per aisle. */
export function slotting(slots: Slot[]): SwapSuggestion[] {
  const out: SwapSuggestion[] = [];
  for (let a = 1; a <= NA; a++) {
    const A = slots.filter((s) => s.aisle === a);
    const slow = A.filter((s) => s.level === 3 || s.level === 4).sort((x, y) => x.avg * x.price - y.avg * y.price)[0];
    const fast = A.filter((s) => s.level === 1 || s.level === 5).sort((x, y) => y.avg * y.price - x.avg * x.price)[0];
    if (!slow || !fast || fast.avg * fast.price < 2 * slow.avg * slow.price) continue;
    const gain =
      7 *
      (fast.avg * fast.price * (LL[slow.level] / LL[fast.level] - 1) -
        slow.avg * slow.price * (1 - LL[fast.level] / LL[slow.level]));
    if (gain > 0) out.push({ fast, slow, gain, key: `${fast.code}|${slow.code}` });
  }
  return out.sort((x, y) => y.gain - x.gain);
}

/** Task type a shelf needs right now, or null if it is fine. */
export function neededTaskType(s: Slot): 'restock' | 'count' | null {
  const st = status(s);
  if (st === 'ok') return null;
  return st === 'phantom' ? 'count' : 'restock';
}

/** Walking order: aisle, then bay (the order an associate walks the store). */
export const walkOrder = (a: Slot, b: Slot) => a.aisle - b.aisle || a.bay - b.bay || a.side - b.side || a.level - b.level;

// ---------------------------------------------------------------------------
// Synthetic store generator (same rules and seed as the prototype)
// ---------------------------------------------------------------------------

export interface GeneratedStore {
  storeName: string;
  slots: Slot[];
  /** Shelf codes of the initial open tasks, most expensive first, with type. */
  tasks: { code: string; type: 'restock' | 'count' }[];
}

export function generateStore(storeName = STORE_NAME_DEFAULT): GeneratedStore {
  let seed = 20261206;
  const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const gauss = () => Math.sqrt(-2 * Math.log(rnd() + 1e-9)) * Math.cos(2 * Math.PI * rnd());

  const out: Slot[] = [];
  DEPTS.forEach(([dept, lift, lo, hi, items], a) => {
    for (const side of [0, 1] as const)
      for (let bay = 1; bay <= NB; bay++)
        for (let level = 1; level <= NL; level++) {
          const bl = bay === 1 || bay === NB ? 1.3 : 1;
          const price = +(lo + rnd() * (hi - lo)).toFixed(2);
          const avg = +(3.1 * lift * LL[level] * bl * Math.exp(gauss() * 0.45) * Math.pow(6 / price, 0.3)).toFixed(2);
          const cap = [24, 30, 36, 48][Math.floor(rnd() * 4)];
          const item = items[(bay + side * 3 + level) % items.length];
          const i = out.length;
          out.push({
            i,
            rowId: '',
            code: shelfCode(a + 1, side, bay, level),
            aisle: a + 1,
            side,
            bay,
            level,
            dept,
            sku: `NM12-${String(i + 1).padStart(4, '0')}`,
            name: `${BRANDS[Math.floor(rnd() * BRANDS.length)]} ${item}`,
            price,
            avg,
            cap,
            on: Math.round(cap * (0.3 + rnd() * 0.65)),
            back: Math.floor(rnd() * 40),
            phantom: false,
            rev: 0,
          });
        }
  });
  const byVel = [...out].sort((x, y) => y.avg * y.price - x.avg * x.price);
  byVel.slice(0, 160).forEach((s) => {
    const r = rnd();
    if (r < 0.3) {
      s.on = 0;
      if (rnd() < 0.3) s.back = 0;
    } else if (r < 0.5) s.on = 1 + Math.floor(rnd() * 3);
  });
  out.forEach((s) => {
    if (rnd() < 0.02) s.on = 0;
  });
  let ph = 0;
  byVel.slice(20, 120).forEach((s) => {
    if (ph < 7 && s.on > 3 && rnd() < 0.12) {
      s.phantom = true;
      ph++;
    }
  });
  out.forEach((s) => (s.rev = +(s.avg * s.price * 90 * (0.85 + rnd() * 0.3)).toFixed(2)));

  const tasks = out
    .map((s) => ({ s, type: neededTaskType(s) }))
    .filter((x): x is { s: Slot; type: 'restock' | 'count' } => x.type !== null)
    .sort((x, y) => risk(y.s) - risk(x.s))
    .map(({ s, type }) => ({ code: s.code, type }));
  return { storeName, slots: out, tasks };
}
