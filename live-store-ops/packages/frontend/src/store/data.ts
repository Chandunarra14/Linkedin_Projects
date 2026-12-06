/**
 * Everything the app reads from and writes to the SQL database, through the
 * app's Rayfin data API. The server enforces who may read or change which rows
 * (see packages/data/src); this module never filters for security, only for
 * display.
 */
import {
  generateStore,
  neededTaskType,
  risk,
  type AppUserRecord,
  type Slot,
  type SwapPlanRecord,
  type SwapSuggestion,
  type TaskRecord,
} from '@rayfin-app/shared';

import { getRayfinClient, type AppClient } from '@/lib/rayfin-client';

// The team list that "Load sample store" writes to AppUser. config/access.json
// is git-ignored; a fresh clone falls back to the example file.
const accessFiles = import.meta.glob<{ storeName?: string; users: { email: string; displayName: string; role: string }[] }>(
  '../../../../config/access*.json',
  { eager: true, import: 'default' },
);
export const ACCESS =
  accessFiles['../../../../config/access.json'] ?? accessFiles['../../../../config/access.example.json'] ?? { users: [] };

export interface Task extends TaskRecord {
  createdAt: Date;
  closedAt: Date | null;
  assignee: string | null;
  closedBy: string | null;
}

export interface StoreData {
  storeName: string;
  slots: Slot[];
  tasks: Task[];
  swaps: SwapPlanRecord[];
  users: AppUserRecord[];
}

export interface Me {
  email: string;
  user: AppUserRecord | null;
}

const num = (v: unknown) => (typeof v === 'number' ? v : Number(v ?? 0));
const bool = (v: unknown) => v === true || v === 'true';
const day = (v: unknown) => (v ? new Date(v as string) : null);
export const sameEmail = (a?: string | null, b?: string | null) => !!a && !!b && a.trim().toLowerCase() === b.trim().toLowerCase();

/** Read every row of an entity, page by page (the API returns 100 by default). */
async function all<T>(client: AppClient, entity: string, fields: string[], order: Record<string, 'asc' | 'desc'>): Promise<T[]> {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const api = (client.data as any)[entity];
  const out: T[] = [];
  let after: string | null = null;
  for (let guard = 0; guard < 100; guard++) {
    let q = api.select(fields).orderBy(order).first(1000);
    if (after) q = q.after(after);
    const page = await q.executePaginated();
    out.push(...(page.items as T[]));
    if (!page.hasNextPage || !page.endCursor) return out;
    after = page.endCursor;
  }
  throw new Error(`Too many pages reading ${entity}.`);
}

export async function loadAll(): Promise<StoreData> {
  const client = await getRayfinClient();
  const [stores, products, shelves, tasks, swaps, users] = await Promise.all([
    all<{ id: string; name: string }>(client, 'Store', ['id', 'name'], { name: 'asc' }),
    all<{ sku: string; name: string; unitPrice: number }>(client, 'Product', ['id', 'sku', 'name', 'unitPrice'], { sku: 'asc' }),
    all<Record<string, unknown>>(
      client,
      'Shelf',
      ['id', 'code', 'aisle', 'side', 'bay', 'level', 'department', 'capacity', 'sku', 'onHand', 'backroomQty', 'avgDailyUnits', 'revenue90d', 'needsCheck'],
      { code: 'asc' },
    ),
    all<Record<string, unknown>>(client, 'Task', ['id', 'shelfId', 'type', 'status', 'assignee', 'createdBy', 'createdAt', 'closedAt', 'closedBy'], { createdAt: 'asc' }),
    all<Record<string, unknown>>(client, 'SwapPlan', ['id', 'fastShelfId', 'slowShelfId', 'estWeeklyGain', 'status', 'createdBy', 'createdAt'], { createdAt: 'asc' }),
    all<AppUserRecord>(client, 'AppUser', ['id', 'email', 'displayName', 'role'], { email: 'asc' }),
  ]);

  const bySku = new Map(products.map((p) => [p.sku, p]));
  const slots: Slot[] = shelves
    .map((r) => {
      const p = bySku.get(String(r.sku));
      return {
        i: 0,
        rowId: String(r.id),
        code: String(r.code),
        aisle: num(r.aisle),
        side: (r.side === 'R' ? 1 : 0) as 0 | 1,
        bay: num(r.bay),
        level: num(r.level),
        dept: String(r.department),
        sku: String(r.sku),
        name: p?.name ?? String(r.sku),
        price: num(p?.unitPrice),
        avg: num(r.avgDailyUnits),
        cap: num(r.capacity),
        on: num(r.onHand),
        back: num(r.backroomQty),
        phantom: bool(r.needsCheck),
        rev: num(r.revenue90d),
      };
    })
    // Same order as the generator (aisle, side, bay, level), so index i is stable.
    .sort((a, b) => a.aisle - b.aisle || a.side - b.side || a.bay - b.bay || a.level - b.level)
    .map((s, i) => ({ ...s, i }));

  return {
    storeName: stores[0]?.name ?? '',
    slots,
    tasks: tasks.map((t) => ({
      ...(t as unknown as TaskRecord),
      createdAt: day(t.createdAt) ?? new Date(0),
      closedAt: day(t.closedAt),
      assignee: (t.assignee as string) || null,
      closedBy: (t.closedBy as string) || null,
    })),
    swaps: swaps.map((s) => ({ ...(s as unknown as SwapPlanRecord), estWeeklyGain: num(s.estWeeklyGain), createdAt: day(s.createdAt) ?? new Date(0) })),
    users,
  };
}

/** Tasks that still need someone (open) or are waiting on the warehouse (ordered). */
export const isActive = (t: Task) => t.status === 'open' || t.status === 'ordered';

/**
 * Auto-create tasks for empty, running-low and needs-check shelves that have
 * no active task yet. Run by managers (who can see every task, so they never
 * create duplicates of a task they can't see).
 */
export async function syncTasks(data: StoreData, me: Me): Promise<number> {
  const client = await getRayfinClient();
  const active = new Set(data.tasks.filter(isActive).map((t) => t.shelfId));
  const missing = data.slots
    .map((s) => ({ s, type: neededTaskType(s) }))
    .filter((x) => x.type && !active.has(x.s.code))
    .sort((a, b) => risk(b.s) - risk(a.s));
  await pool(missing, 6, ({ s, type }) =>
    client.data.Task.create({
      shelfId: s.code,
      type: type!,
      status: 'open',
      assignee: null as unknown as string,
      createdBy: me.email,
      createdAt: new Date(),
    }),
  );
  return missing.length;
}

// ---------- actions (each stamps who and when) ----------

const closeStamp = (me: Me) => ({ closedAt: new Date(), closedBy: me.email });

/** "Restocked": move stock from the backroom to the shelf and close the task. */
export async function restock(task: Task, s: Slot, me: Me) {
  const client = await getRayfinClient();
  const mv = Math.min(s.back, s.cap - s.on);
  await client.data.Shelf.update({ id: s.rowId }, { onHand: s.on + mv, backroomQty: s.back - mv, needsCheck: false });
  await client.data.Task.update({ id: task.id }, { status: 'done', ...closeStamp(me) });
}

/** "Order from warehouse": the backroom is empty, so the fix becomes an order. */
export async function orderFromWarehouse(task: Task, me: Me) {
  const client = await getRayfinClient();
  await client.data.Task.update({ id: task.id }, { status: 'ordered', type: 'order', ...closeStamp(me) });
}

/** "Checked: it's empty" (true) or "Checked: it's there" (false). */
export async function checked(task: Task, s: Slot, empty: boolean, me: Me) {
  const client = await getRayfinClient();
  await client.data.Shelf.update({ id: s.rowId }, empty ? { needsCheck: false, onHand: 0 } : { needsCheck: false });
  await client.data.Task.update({ id: task.id }, { status: 'done', ...closeStamp(me) });
}

/** "Shelf looks empty? Ask for a check". */
export async function askForCheck(s: Slot, me: Me, isManager: boolean) {
  const client = await getRayfinClient();
  await client.data.Shelf.update({ id: s.rowId }, { needsCheck: true });
  await client.data.Task.create({
    shelfId: s.code,
    type: 'count',
    status: 'open',
    // An associate's own request lands on their list; a manager's is unassigned until assigned.
    assignee: (isManager ? null : me.email) as unknown as string,
    createdBy: me.email,
    createdAt: new Date(),
  });
}

export async function assign(task: Task, email: string | null) {
  const client = await getRayfinClient();
  await client.data.Task.update({ id: task.id }, { assignee: email as unknown as string });
}

export async function planSwap(g: SwapSuggestion, me: Me) {
  const client = await getRayfinClient();
  await client.data.SwapPlan.create({
    fastShelfId: g.fast.code,
    slowShelfId: g.slow.code,
    estWeeklyGain: Math.round(g.gain * 100) / 100,
    status: 'planned',
    createdBy: me.email,
    createdAt: new Date(),
  });
}

// ---------- sample data ----------

/** Raised when Fabric stops answering, so the load can stop cleanly and resume later. */
export class StalledError extends Error {}

const STALL_MS = 45_000;
const RETRY_WAITS = [2_000, 5_000, 10_000];
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const transient = (e: unknown) => /502|503|504|unavailable|ETIMEDOUT|ECONNRESET|Failed to fetch|NetworkError|network/i.test(String((e as Error)?.message ?? e));

/**
 * One API call with a stall timeout and retries for connection failures.
 * A 502 from the local dev proxy means the call never reached the backend, so
 * a retry is safe. A stall (no answer at all) is NOT retried, because the call
 * may still land; the loader stops and the next run tidies any duplicate.
 */
async function call<T>(fn: () => Promise<T>): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      return await Promise.race([
        fn(),
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new StalledError('Fabric stopped answering.')), STALL_MS);
        }),
      ]);
    } catch (e) {
      if (e instanceof StalledError || !transient(e) || attempt >= RETRY_WAITS.length) throw e;
      await sleep(RETRY_WAITS[attempt]);
    } finally {
      clearTimeout(timer);
    }
  }
}

/** Keep the first row per key; return [kept by key, duplicate rows]. */
function dedupe<T>(rows: T[], key: (r: T) => string): [Map<string, T>, T[]] {
  const kept = new Map<string, T>();
  const extra: T[] = [];
  for (const r of rows) {
    if (kept.has(key(r))) extra.push(r);
    else kept.set(key(r), r);
  }
  return [kept, extra];
}

/**
 * Load (or reset) the synthetic sample store: 1,000 shelves, their products,
 * the team list from config/access.json and the starting tasks. Only managers
 * are allowed to do this by the server rules.
 *
 * It is resumable and cheap to re-run: products and shelves that already exist
 * are kept (shelves are reset to the sample values in place), only missing rows
 * are created, and duplicates from an interrupted run are removed. Tasks and
 * swap plans are cleared and re-created.
 */
export async function loadSampleStore(me: Me, progress: (done: number, total: number, what: string) => void) {
  if (!ACCESS.users.some((u) => u.role === 'manager')) throw new Error('config/access.json has no manager, so nobody could manage the store. Add one and rebuild.');
  const client = await getRayfinClient();
  const g = generateStore(ACCESS.storeName);
  const associates = ACCESS.users.filter((u) => u.role === 'associate').map((u) => u.email.trim().toLowerCase());

  progress(0, 1, 'Reading what is already saved');
  const [stores, products, shelves, tasks, swaps, users] = await Promise.all([
    call(() => all<{ id: string; name: string }>(client, 'Store', ['id', 'name'], { name: 'asc' })),
    call(() => all<{ id: string; sku: string; name: string; department: string; unitPrice: number }>(client, 'Product', ['id', 'sku', 'name', 'department', 'unitPrice'], { sku: 'asc' })),
    call(() => all<Record<string, unknown>>(client, 'Shelf', ['id', 'code', 'sku', 'capacity', 'onHand', 'backroomQty', 'avgDailyUnits', 'revenue90d', 'needsCheck'], { code: 'asc' })),
    call(() => all<{ id: string }>(client, 'Task', ['id'], { createdAt: 'asc' })),
    call(() => all<{ id: string }>(client, 'SwapPlan', ['id'], { createdAt: 'asc' })),
    call(() => all<AppUserRecord>(client, 'AppUser', ['id', 'email', 'displayName', 'role'], { email: 'asc' })),
  ]);
  const [storeBy, extraStores] = dedupe(stores, () => 'store');
  const [productBy, extraProducts] = dedupe(products, (p) => p.sku);
  const [shelfBy, extraShelves] = dedupe(shelves, (s) => String(s.code));
  const [userBy, extraUsers] = dedupe(users, (u) => u.email.trim().toLowerCase());
  const wantedUsers = new Set(ACCESS.users.map((u) => u.email.trim().toLowerCase()));
  const staleUsers = [...userBy.values()].filter((u) => !wantedUsers.has(u.email.trim().toLowerCase()));

  const shelfValues = (s: Slot) => ({
    code: s.code, aisle: s.aisle, side: s.side ? 'R' : 'L', bay: s.bay, level: s.level, department: s.dept,
    capacity: s.cap, sku: s.sku, onHand: s.on, backroomQty: s.back, avgDailyUnits: s.avg, revenue90d: s.rev, needsCheck: s.phantom,
  });
  const changed = (row: Record<string, unknown>, s: Slot) =>
    num(row.onHand) !== s.on || num(row.backroomQty) !== s.back || bool(row.needsCheck) !== s.phantom ||
    num(row.capacity) !== s.cap || Math.abs(num(row.avgDailyUnits) - s.avg) > 0.005 || Math.abs(num(row.revenue90d) - s.rev) > 0.005 || row.sku !== s.sku;

  const jobs: { what: string; run: () => Promise<unknown> }[] = [];
  const add = (what: string, run: () => Promise<unknown>) => jobs.push({ what, run });
  tasks.forEach((t) => add('Clearing tasks', () => client.data.Task.delete({ id: t.id })));
  swaps.forEach((s) => add('Clearing swap plans', () => client.data.SwapPlan.delete({ id: s.id })));
  [...extraShelves].forEach((s) => add('Removing duplicates', () => client.data.Shelf.delete({ id: String(s.id) })));
  [...extraProducts].forEach((p) => add('Removing duplicates', () => client.data.Product.delete({ id: p.id })));
  [...extraStores].forEach((s) => add('Removing duplicates', () => client.data.Store.delete({ id: s.id })));
  [...extraUsers, ...staleUsers].forEach((u) => add('Updating team list', () => client.data.AppUser.delete({ id: u.id })));
  const store = storeBy.get('store');
  if (!store) add('Creating store', () => client.data.Store.create({ name: g.storeName }));
  else if (store.name !== g.storeName) add('Updating store', () => client.data.Store.update({ id: store.id }, { name: g.storeName }));
  ACCESS.users.forEach((u) => {
    const email = u.email.trim().toLowerCase();
    const row = userBy.get(email);
    if (!row) add('Creating team list', () => client.data.AppUser.create({ email, displayName: u.displayName, role: u.role }));
    else if (row.displayName !== u.displayName || row.role !== u.role)
      add('Updating team list', () => client.data.AppUser.update({ id: row.id }, { displayName: u.displayName, role: u.role }));
  });
  g.slots.forEach((s) => {
    const p = productBy.get(s.sku);
    if (!p) add('Creating products', () => client.data.Product.create({ sku: s.sku, name: s.name, department: s.dept, unitPrice: s.price }));
    else if (p.name !== s.name || Math.abs(num(p.unitPrice) - s.price) > 0.005)
      add('Updating products', () => client.data.Product.update({ id: p.id }, { name: s.name, department: s.dept, unitPrice: s.price }));
  });
  g.slots.forEach((s) => {
    const row = shelfBy.get(s.code);
    if (!row) add('Creating shelves', () => client.data.Shelf.create(shelfValues(s)));
    else if (changed(row, s)) add('Resetting shelves', () => client.data.Shelf.update({ id: String(row.id) }, shelfValues(s)));
  });
  // Same as the prototype: the 9 most expensive fixes start assigned to the first three associates.
  g.tasks.forEach((t, k) =>
    add('Creating tasks', () =>
      client.data.Task.create({
        shelfId: t.code,
        type: t.type,
        status: 'open',
        assignee: (k < 9 && associates.length ? associates[k % Math.min(3, associates.length)] : null) as unknown as string,
        createdBy: me.email,
        createdAt: new Date(),
      }),
    ),
  );

  // Run in phases (each phase's "what"), in order, a few requests at a time.
  let done = 0;
  const phases = [...new Set(jobs.map((j) => j.what))];
  try {
    for (const what of phases) {
      await pool(jobs.filter((j) => j.what === what), 4, async (j) => {
        await call(j.run);
        progress(++done, jobs.length, what);
      });
    }
  } catch (e) {
    if (e instanceof StalledError || transient(e)) {
      throw new Error(
        `Fabric stopped answering after ${done.toLocaleString()} of ${jobs.length.toLocaleString()} saves. Nothing is lost: wait a minute and click the button again to continue from where it stopped.`,
      );
    }
    throw e;
  }
}

/** Run `fn` over items with at most `size` requests in flight; stops at the first error. */
async function pool<T>(items: T[], size: number, fn: (item: T) => Promise<unknown>) {
  let next = 0;
  let failed = false;
  const worker = async () => {
    while (!failed && next < items.length) {
      try {
        await fn(items[next++]);
      } catch (e) {
        failed = true;
        throw e;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(size, items.length) }, worker));
}
