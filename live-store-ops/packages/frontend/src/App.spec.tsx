import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { generateStore, risk, type AppUserRecord } from '@rayfin-app/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { StoreData, Task } from '@/store/data';

// ---- fake signed-in user ----
let signedInEmail = 'manager@example.com';
vi.mock('@/hooks/auth.context', () => ({
  useAuth: () => ({ session: { user: { id: 'x', email: signedInEmail }, isAuthenticated: true, isAnonymous: false } }),
}));

// ---- fake database, built from the same synthetic generator ----
const USERS: AppUserRecord[] = [
  { id: 'u1', email: 'manager@example.com', displayName: 'Morgan', role: 'manager' },
  { id: 'u2', email: 'emily@example.com', displayName: 'Emily', role: 'associate' },
  { id: 'u3', email: 'marcus@example.com', displayName: 'Marcus', role: 'associate' },
];
function fakeStore(): StoreData {
  const g = generateStore('Test Market');
  const slots = g.slots.map((s) => ({ ...s, rowId: `row-${s.i}` }));
  const tasks: Task[] = g.tasks.map((t, k) => ({
    id: `t${k}`,
    shelfId: t.code,
    type: t.type,
    status: 'open',
    assignee: k < 9 ? ['emily@example.com', 'marcus@example.com'][k % 2] : null,
    createdBy: 'manager@example.com',
    createdAt: new Date(),
    closedAt: null,
    closedBy: null,
  }));
  return { storeName: 'Test Market', slots, tasks, swaps: [], users: USERS };
}
let db: StoreData = fakeStore();

const calls = vi.hoisted(() => ({
  restock: vi.fn(async () => {}),
  orderFromWarehouse: vi.fn(async () => {}),
  checked: vi.fn(async () => {}),
  askForCheck: vi.fn(async () => {}),
  assign: vi.fn(async () => {}),
  planSwap: vi.fn(async () => {}),
  syncTasks: vi.fn(async () => 0),
  loadSampleStore: vi.fn(async () => {}),
}));
vi.mock('@/store/data', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/store/data')>();
  return { ...actual, ...calls, loadAll: vi.fn(async () => db) };
});

import App from '@/App';

beforeEach(() => {
  db = fakeStore();
  signedInEmail = 'manager@example.com';
  Object.values(calls).forEach((f) => f.mockClear());
});

describe('Live Store & Warehouse Ops', () => {
  it('shows the problems, the 30-second steps and the manager KPIs from the data', async () => {
    render(<App />);
    expect(screen.getByRole('heading', { name: 'The problems it solves' })).toBeInTheDocument();
    expect(screen.getByLabelText('Try it in 30 seconds')).toBeInTheDocument();
    await screen.findByText('Test Market · Floor');
    const empty = db.slots.filter((s) => s.on === 0);
    const lost = empty.reduce((t, s) => t + s.avg * s.price, 0);
    expect(screen.getByText('Empty shelves').parentElement).toHaveTextContent(String(empty.length));
    expect(screen.getByText('Sales lost per day').parentElement).toHaveTextContent('$' + Math.round(lost).toLocaleString('en-US'));
    expect(screen.getByText('Shelves stocked').parentElement).toHaveTextContent(((1 - empty.length / 1000) * 100).toFixed(1) + '%');
  });

  it('ranks Fix first by dollars at risk and restocks through the API', async () => {
    render(<App />);
    await screen.findByText(/fixes, most expensive first/);
    const top = db.slots.find((s) => s.code === db.tasks[0].shelfId)!;
    const cards = document.querySelectorAll('.pane .q');
    expect(cards[0]).toHaveTextContent(top.name);
    expect(cards[0]).toHaveTextContent('$' + Math.round(risk(top)) + '/day');
    fireEvent.click(within(cards[0] as HTMLElement).getByRole('button', { name: 'Restocked' }));
    await waitFor(() => expect(calls.restock).toHaveBeenCalledTimes(1));
    expect(calls.restock).toHaveBeenCalledWith(
      expect.objectContaining({ id: db.tasks[0].id }),
      expect.objectContaining({ code: top.code }),
      expect.objectContaining({ email: 'manager@example.com' }),
    );
  });

  it('turns the fix into a warehouse order when the backroom is empty', async () => {
    const t = db.tasks.find((x) => x.type === 'restock' && db.slots.find((s) => s.code === x.shelfId)!.back === 0)!;
    db.tasks = [t];
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Order from warehouse' }));
    await waitFor(() => expect(calls.orderFromWarehouse).toHaveBeenCalledWith(expect.objectContaining({ id: t.id }), expect.anything()));
  });

  it('lets a manager assign a fix to an associate', async () => {
    render(<App />);
    await screen.findByText(/fixes, most expensive first/);
    const select = document.querySelector('.pane .q select') as HTMLSelectElement;
    fireEvent.change(select, { target: { value: 'marcus@example.com' } });
    await waitFor(() => expect(calls.assign).toHaveBeenCalledWith(expect.objectContaining({ id: db.tasks[0].id }), 'marcus@example.com'));
  });

  it('plans a better-spot swap', async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole('tab', { name: 'Better spots' }));
    fireEvent.click(screen.getAllByRole('button', { name: 'Plan this swap' })[0]);
    await waitFor(() => expect(calls.planSwap).toHaveBeenCalledTimes(1));
  });

  it("lets a manager preview Emily's list", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Associate (Emily)' }));
    expect(await screen.findByText("Emily's list on their phone, in the order they walk the store.")).toBeInTheDocument();
    expect(screen.queryByText(/Priya/)).not.toBeInTheDocument();
  });

  it('gives a signed-in associate only their list, in walking order, with big buttons', async () => {
    signedInEmail = 'emily@example.com';
    // The server only returns Emily's tasks to Emily.
    db.tasks = db.tasks.filter((t) => t.assignee === 'emily@example.com');
    render(<App />);
    await screen.findByText('Your list, in the order you walk the store.');
    expect(screen.queryByRole('tab', { name: 'Fix first' })).not.toBeInTheDocument();
    expect(screen.getByText('Emily · Associate')).toBeInTheDocument();
    const cards = [...document.querySelectorAll('.pane .q')];
    expect(cards).toHaveLength(db.tasks.length);
    const aisles = cards.map((c) => Number(c.textContent!.match(/Aisle (\d+)/)![1]));
    expect(aisles).toEqual([...aisles].sort((a, b) => a - b));
    expect(document.querySelector('.pane .q .r3.big')).not.toBeNull();
    expect(document.querySelector('.pane select')).toBeNull();
  });

  it('asks someone not on the team list to get added', async () => {
    signedInEmail = 'stranger@example.com';
    render(<App />);
    expect(await screen.findByRole('heading', { name: "You're not on the team list" })).toBeInTheDocument();
  });

  it('offers the sample store when the database is empty', async () => {
    db = { storeName: '', slots: [], tasks: [], swaps: [], users: [] };
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Load sample store' }));
    await waitFor(() => expect(calls.loadSampleStore).toHaveBeenCalledTimes(1));
  });
});
