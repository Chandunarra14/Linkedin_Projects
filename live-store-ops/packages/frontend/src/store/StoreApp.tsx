import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { LVL, ST, risk, slotting, status, walkOrder, type Slot, type SwapSuggestion } from '@rayfin-app/shared';

import { useAuth } from '@/hooks/auth.context';
import {
  ACCESS,
  askForCheck,
  assign,
  checked,
  loadAll,
  loadSampleStore,
  orderFromWarehouse,
  planSwap,
  restock,
  sameEmail,
  syncTasks,
  type Me,
  type StoreData,
  type Task,
} from './data';
import { LEGENDS, type ColorMode } from './legend';
import type { Store3D } from './Store3D';
import './store.css';

const money = (v: number) => '$' + Math.round(v).toLocaleString('en-US');
const when = (d: Date | null) =>
  d ? d.toLocaleString('en-US', { weekday: 'short', hour: 'numeric', minute: '2-digit' }) : '';
const POLL_MS = 30_000;

type Tab = 'queue' | 'shelf' | 'slot' | 'mine';

function errorText(e: unknown): string {
  const m = e instanceof Error ? e.message : String(e);
  if (/403|forbidden|not authori[sz]ed|permission/i.test(m)) return `The server refused this change for your account. ${m}`;
  return m;
}

export function StoreApp() {
  const { session } = useAuth();
  const email = (session?.user?.email ?? '').trim().toLowerCase();
  const [data, setData] = useState<StoreData | null>(null);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [seed, setSeed] = useState<{ done: number; total: number; what: string } | null>(null);

  const me: Me = useMemo(
    () => ({ email, user: data?.users.find((u) => sameEmail(u.email, email)) ?? null }),
    [data, email],
  );
  const isManager = me.user?.role === 'manager';

  const reload = useCallback(async (sync: boolean) => {
    let d = await loadAll();
    const meNow: Me = { email, user: d.users.find((u) => sameEmail(u.email, email)) ?? null };
    if (sync && meNow.user?.role === 'manager' && d.slots.length) {
      // Auto-create tasks for empty, running-low and needs-check shelves.
      if ((await syncTasks(d, meNow)) > 0) d = await loadAll();
    }
    setData(d);
    setLoadError('');
  }, [email]);

  useEffect(() => {
    Promise.resolve()
      .then(() => reload(true))
      .catch((e) => setLoadError(errorText(e)));
  }, [reload]);

  // Keep the floor live for everyone: reload every 30 seconds while idle.
  useEffect(() => {
    if (busy || seed) return;
    const t = setInterval(() => reload(true).catch(() => {}), POLL_MS);
    return () => clearInterval(t);
  }, [busy, seed, reload]);

  const run = useCallback(
    async (key: string, fn: () => Promise<unknown>) => {
      setBusy(key);
      setActionError('');
      try {
        await fn();
        await reload(true);
      } catch (e) {
        setActionError(errorText(e));
        await reload(false).catch(() => {});
      } finally {
        setBusy(null);
      }
    },
    [reload],
  );

  const runSeed = async () => {
    if (data?.slots.length && !window.confirm('Reload the sample store? This deletes every shelf, task and swap plan and loads the 1,000-shelf sample store again.')) return;
    setActionError('');
    setSeed({ done: 0, total: 1, what: 'Starting' });
    try {
      await loadSampleStore({ email, user: me.user }, (done, total, what) => setSeed({ done, total, what }));
      await reload(true);
    } catch (e) {
      setActionError(errorText(e));
      await reload(false).catch(() => {});
    } finally {
      setSeed(null);
    }
  };

  return (
    <div className="lso">
      <header className="wrap top">
        <div>
          <h1>
            Live Store &amp; Warehouse Ops <span>live</span>
          </h1>
          <p>See every empty shelf in your store, know what each one is costing you, and get your team fixing the expensive ones first.</p>
        </div>
        <div className="note">{data?.storeName || ACCESS.storeName || 'Your store'} · sample data, generated for this demo</div>
      </header>

      <Problems />

      <main className="wrap">
        <ol className="try" aria-label="Try it in 30 seconds">
          <li>
            <span>Click the top item in <b>Fix first</b>. The store flies to that empty shelf.</span>
          </li>
          <li>
            <span>Click <b>Restocked</b>. The shelf fills and lost sales drop at the top.</span>
          </li>
          <li>
            <span>Switch to <b>Associate ({ACCESS.users.find((u) => u.role === 'associate')?.displayName ?? 'Priya'})</b> to see what staff see on their phone.</span>
          </li>
        </ol>

        {loadError ? (
          <section className="app setup" role="alert">
            <h2>Couldn't load the store</h2>
            <p className="sub">{loadError}</p>
            <button className="b pri" onClick={() => reload(true).catch((e) => setLoadError(errorText(e)))}>Try again</button>
          </section>
        ) : !data ? (
          <section className="app setup" aria-busy="true">
            <p className="sub">Loading the store…</p>
          </section>
        ) : seed ? (
          <section className="app setup" aria-live="polite">
            <h2>Loading the sample store…</h2>
            <p className="sub">{seed.what} · {seed.done.toLocaleString()} of {seed.total.toLocaleString()} saves. Keep this tab open.</p>
            <div className="progress"><i style={{ width: `${Math.round((seed.done / Math.max(1, seed.total)) * 100)}%` }} /></div>
          </section>
        ) : !data.slots.length ? (
          <section className="app setup">
            <h2>No store data yet</h2>
            <p className="sub">
              Load the synthetic sample store: 10 aisles, 2 sides, 10 bays and 5 levels (1,000 shelves), plus the team list from config/access.json. Only managers can do this.
            </p>
            {actionError && <p className="err" role="alert">{actionError}</p>}
            <button className="b pri" onClick={runSeed}>Load sample store</button>
            <p className="who">Signed in as {email || 'unknown'}</p>
          </section>
        ) : !me.user ? (
          <section className="app setup">
            <h2>You're not on the team list</h2>
            <p className="sub">
              You're signed in as <b>{email || 'an unknown account'}</b>, but there's no team member with that email. Ask a store manager to add you in config/access.json and reload the team list.
            </p>
          </section>
        ) : (
          <Floor data={data} me={me} isManager={isManager} busy={busy} actionError={actionError} run={run} />
        )}

        <p className="note">
          Drag to turn the store, scroll to zoom. Click any shelf or any item in the list and the store takes you there. Changes save to the store database and show up for everyone. Sample data
          {isManager && data?.slots.length ? (
            <>
              ; <button className="chip" style={{ minHeight: 30, padding: '3px 8px' }} onClick={runSeed} disabled={!!busy}>reload sample data</button>
            </>
          ) : '.'}
        </p>
      </main>

      <HowItWorks />
    </div>
  );
}

function Problems() {
  const items: [string, string][] = [
    ['Empty shelves nobody notices', "every empty shelf shows up live, with what it's costing per day."],
    ['Staff fix the wrong things first', 'one list ranked by dollars, on their phone, in the order they walk.'],
    ["Stock that's only on paper", "items the system says are there but stopped selling get flagged for a quick check, so reorders don't stop."],
    ['Best sellers in bad spots', 'suggests shelf swaps that move best sellers to eye level, with the weekly gain.'],
    ['Empty backroom, wasted trips', 'if the back is out, the fix turns into a warehouse order automatically.'],
    ['No view of the floor from the office', 'every shelf and open fix on one screen, with who did what and when.'],
  ];
  return (
    <section className="wrap probs" aria-labelledby="ph">
      <h2 id="ph">The problems it solves</h2>
      <div className="pgrid">
        {items.map(([h, p]) => (
          <div className="pb" key={h}>
            <h3>{h}</h3>
            <p>
              <b>Fix:</b> {p}
            </p>
          </div>
        ))}
      </div>
    </section>
  );
}

function HowItWorks() {
  return (
    <section className="band dark">
      <div className="wrap">
        <h2>How it works</h2>
        <p className="lede">Three steps, using data your store already has.</p>
        <ol className="how">
          <li><b>Connect</b><span>Plug in the sales and inventory data from your point-of-sale and stock systems.</span></li>
          <li><b>See</b><span>The app draws your store and marks every problem, ranked by how much money it's costing.</span></li>
          <li><b>Fix</b><span>Staff get their list on their phone, tap done, and the store updates for everyone.</span></li>
        </ol>
        <div className="cta">
          <p>
            <strong>Want to see it with your store's data?</strong>Runs on Microsoft Fabric inside your own Microsoft account, and your team signs in with the work login they already use.
          </p>
          <span className="who2">Chandu Narra · Sriniworks</span>
        </div>
      </div>
    </section>
  );
}

interface FloorProps {
  data: StoreData;
  me: Me;
  isManager: boolean;
  busy: string | null;
  actionError: string;
  run: (key: string, fn: () => Promise<unknown>) => Promise<void>;
}

function Floor({ data, me, isManager, busy, actionError, run }: FloorProps) {
  const { slots, tasks, swaps, users } = data;
  const associates = users.filter((u) => u.role === 'associate');
  // Managers can preview the associate view; associates always get it.
  const [preview, setPreview] = useState(false);
  const viewer = isManager && preview ? associates[0] ?? null : me.user;
  const asAssociate = !isManager || preview;
  const [tab, setTab] = useState<Tab>(asAssociate ? 'mine' : 'queue');
  const [mode, setMode] = useState<ColorMode>('status');
  const [sel, setSel] = useState<number[]>([]);
  const [aisle, setAisle] = useState(1);
  const store3d = useRef<Store3D | null>(null);
  const [has3d, setHas3d] = useState<'loading' | 'ok' | 'failed'>('loading');

  const byCode = useMemo(() => new Map(slots.map((s) => [s.code, s])), [slots]);
  const nameOf = useCallback((mail: string | null | undefined) => users.find((u) => sameEmail(u.email, mail))?.displayName ?? mail ?? '', [users]);

  const tabs: [Tab, string][] = asAssociate ? [['mine', 'My list'], ['shelf', 'Shelf']] : [['queue', 'Fix first'], ['shelf', 'Shelf'], ['slot', 'Better spots']];
  const curTab = tabs.some(([k]) => k === tab) ? tab : tabs[0][0];

  // ---------- 3D ----------
  const stageRef = useRef<HTMLDivElement>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let cancelled = false;
    let s3: Store3D | null = null;
    (async () => {
      await document.fonts?.ready;
      if (cancelled || !stageRef.current || !tipRef.current) return;
      try {
        // three.js is loaded only when the 3D view starts, so the lists show sooner.
        const { Store3D } = await import('./Store3D');
        if (cancelled || !stageRef.current || !tipRef.current) return;
        s3 = new Store3D(stageRef.current, tipRef.current, []); // shelves arrive via setSlots below
        store3d.current = s3;
        setHas3d('ok');
      } catch {
        setHas3d('failed');
      }
    })();
    return () => {
      cancelled = true;
      s3?.dispose();
      store3d.current = null;
    };
    // Build the scene once; data changes go through setSlots below.
  }, []);
  useEffect(() => store3d.current?.setSlots(slots), [slots, has3d]);
  useEffect(() => store3d.current?.setMode(mode), [mode, has3d]);
  useEffect(() => store3d.current?.setSelection(sel), [sel, has3d]);
  useEffect(() => {
    if (!store3d.current) return;
    store3d.current.onPick = (i) => {
      setSel(i >= 0 ? [i] : []);
      if (i >= 0) setTab('shelf');
    };
  }, [has3d]);

  const selectSlot = (i: number) => {
    setSel([i]);
    store3d.current?.flyToSlot(i);
  };

  // ---------- KPIs ----------
  const oos = slots.filter((s) => s.on === 0);
  const lost = oos.reduce((t, s) => t + s.avg * s.price, 0);
  const open = tasks.filter((t) => t.status === 'open');
  const today = new Date().toDateString();
  const won = tasks
    .filter((t) => t.status === 'done' && t.type === 'restock' && t.closedAt?.toDateString() === today)
    .reduce((sum, t) => {
      const s = byCode.get(t.shelfId);
      return sum + (s ? s.avg * s.price : 0);
    }, 0);
  const checks = slots.filter((s) => s.phantom).length;
  const kpis: [string, string | number, string, string?][] = [
    ['Shelves stocked', ((1 - oos.length / slots.length) * 100).toFixed(1) + '%', `of ${slots.length.toLocaleString()} shelves`],
    ['Empty shelves', oos.length, 'right now', 'hot'],
    ['Sales lost per day', money(lost), `about $${Math.round((lost * 30) / 1000)}K a month`, 'hot'],
    ['Fixes waiting', open.length, won ? `${money(won)}/day won back` : 'ranked by dollars'],
    ['Stock to double-check', checks, 'system says yes, shelf says no'],
  ];

  // ---------- task card ----------
  const taskActions = (t: Task, s: Slot, big: boolean, primaryLabel?: string) => {
    if (t.status !== 'open') {
      return (
        <span className="who">
          {t.status === 'ordered' ? 'Waiting on warehouse delivery' : 'Done'}
          {t.closedBy ? ` · ${nameOf(t.closedBy)}, ${when(t.closedAt)}` : ''}
        </span>
      );
    }
    const dis = !!busy;
    if (t.type === 'count') {
      return (
        <>
          <button className="b pri" disabled={dis} onClick={(e) => (e.stopPropagation(), run(t.id, () => checked(t, s, true, me)))}>
            {busy === t.id ? 'Saving…' : "Checked: it's empty"}
          </button>
          <button className="b" disabled={dis} onClick={(e) => (e.stopPropagation(), run(t.id, () => checked(t, s, false, me)))}>
            Checked: it's there
          </button>
        </>
      );
    }
    return (
      <>
        <button
          className="b pri"
          disabled={dis}
          onClick={(e) => (e.stopPropagation(), run(t.id, () => (s.back > 0 ? restock(t, s, me) : orderFromWarehouse(t, me))))}
        >
          {busy === t.id ? 'Saving…' : s.back > 0 ? primaryLabel ?? 'Restocked' : 'Order from warehouse'}
        </button>
        {!asAssociate && !big && (
          <select
            className="b"
            aria-label={`${t.assignee ? 'Reassign' : 'Assign'} ${s.name}`}
            value={t.assignee ?? ''}
            disabled={dis}
            onClick={(e) => e.stopPropagation()}
            onChange={(e) => run(t.id, () => assign(t, e.target.value || null))}
          >
            <option value="">{t.assignee ? 'Unassign' : 'Assign'}</option>
            {associates.map((u) => (
              <option key={u.id} value={u.email}>
                {t.assignee ? `Reassign: ${u.displayName}` : u.displayName}
              </option>
            ))}
          </select>
        )}
      </>
    );
  };

  const taskCard = (t: Task, big = false) => {
    const s = byCode.get(t.shelfId);
    if (!s) return null;
    const st = t.status === 'ordered' ? 'order' : status(s);
    const r = risk(s);
    return (
      <div
        key={t.id}
        className={`q ${sel.includes(s.i) ? 'sel' : ''}`}
        role="button"
        tabIndex={0}
        onClick={() => selectSlot(s.i)}
        onKeyDown={(e) => e.key === 'Enter' && e.target === e.currentTarget && selectSlot(s.i)}
      >
        <div className="r1">
          <span className="nm">{s.name}</span>
          <span className="money">{r && t.status === 'open' ? money(r) + '/day' : ''}</span>
        </div>
        <div className="r2">
          <span className={`pill p-${st}`}>{ST[st]}</span> Aisle {s.aisle} {s.dept} · {LVL[s.level]} · {s.back ? `${s.back} in back` : 'none in back'}
        </div>
        <div className={`r3 ${big ? 'big' : ''}`}>
          {taskActions(t, s, big)}
          {!asAssociate && t.assignee && <span className="who">· {nameOf(t.assignee)}</span>}
        </div>
      </div>
    );
  };

  // ---------- panes ----------
  let pane: React.ReactNode;
  if (curTab === 'queue') {
    const ranked = [...open].sort((a, b) => risk(byCode.get(b.shelfId)!) - risk(byCode.get(a.shelfId)!));
    const rest = tasks
      .filter((t) => t.status !== 'open' && t.closedAt)
      .sort((a, b) => b.closedAt!.getTime() - a.closedAt!.getTime())
      .slice(0, 5);
    pane = (
      <>
        <p className="sub">{ranked.length} fixes, most expensive first. Click one to see the shelf.</p>
        {ranked.slice(0, 40).map((t) => taskCard(t))}
        {rest.length > 0 && (
          <>
            <p className="sub" style={{ marginTop: 14 }}>Just fixed</p>
            {rest.map((t) => taskCard(t))}
          </>
        )}
      </>
    );
  } else if (curTab === 'mine') {
    const mine = open
      .filter((t) => sameEmail(t.assignee, viewer?.email))
      .sort((a, b) => walkOrder(byCode.get(a.shelfId)!, byCode.get(b.shelfId)!));
    const who = viewer?.displayName ?? 'Your';
    pane = (
      <>
        <p className="sub">
          {isManager ? `${who}'s list on their phone, in the order they walk the store.` : 'Your list, in the order you walk the store.'}
        </p>
        {mine.length ? mine.map((t) => taskCard(t, true)) : <p className="empty">All done. New fixes show up here when the manager assigns them.</p>}
      </>
    );
  } else if (curTab === 'shelf') {
    pane = sel.length === 1 && slots[sel[0]] ? shelfDetail(slots[sel[0]]) : <p className="empty">Click any shelf in the store to see what's on it and what to do.</p>;
  } else {
    const sug = slotting(slots);
    pane = (
      <>
        <p className="sub">
          Shoppers buy more of what sits at eye level. These are best sellers stuck low or high, and slow sellers taking the best spot in the same aisle. Swap them for the extra sales shown.
        </p>
        {sug.map((g) => swapCard(g))}
      </>
    );
  }

  function swapCard(g: SwapSuggestion) {
    const plan = swaps.find((p) => p.fastShelfId === g.fast.code && p.slowShelfId === g.slow.code && p.status === 'planned');
    return (
      <div
        key={g.key}
        className={`q ${sel.includes(g.fast.i) ? 'sel' : ''}`}
        role="button"
        tabIndex={0}
        onClick={() => {
          setSel([g.fast.i, g.slow.i]);
          store3d.current?.flyToSlot(g.fast.i);
        }}
      >
        <div className="r1">
          <span className="nm">Aisle {g.fast.aisle} {g.fast.dept}</span>
          <span className="money">+{money(g.gain)}/wk</span>
        </div>
        <div className="r2">
          Move to eye level: <b>{g.fast.name}</b> ({LVL[g.fast.level]}, {g.fast.avg.toFixed(1)}/day)
          <br />
          Move down: <b>{g.slow.name}</b> ({LVL[g.slow.level]}, {g.slow.avg.toFixed(1)}/day)
        </div>
        <div className="r3">
          {plan ? (
            <span className="pill p-ok" title={`Planned by ${nameOf(plan.createdBy)}, ${when(plan.createdAt)}`}>
              Planned by {nameOf(plan.createdBy)}
            </span>
          ) : (
            <button className="b pri" disabled={!!busy} onClick={(e) => (e.stopPropagation(), run(g.key, () => planSwap(g, me)))}>
              {busy === g.key ? 'Saving…' : 'Plan this swap'}
            </button>
          )}
        </div>
      </div>
    );
  }

  function shelfDetail(s: Slot) {
    const st = status(s);
    const t = tasks.find((x) => x.shelfId === s.code && x.status === 'open');
    const ordered = tasks.find((x) => x.shelfId === s.code && x.status === 'ordered');
    const d = s.on / Math.max(s.avg, 0.01);
    const col = { oos: 'var(--oos)', low: 'var(--low)', phantom: 'var(--ph)', ok: 'var(--ok)' }[st];
    const canAct = t && (!asAssociate || sameEmail(t.assignee, viewer?.email) || !isManager);
    return (
      <div className="det">
        <span className={`pill p-${st}`}>{ST[st]}</span>
        <h3>{s.name}</h3>
        <p className="sub">
          {s.code} · Aisle {s.aisle} {s.dept} · bay {s.bay} · {LVL[s.level]} · ${s.price.toFixed(2)}
        </p>
        <small className="who">On shelf {s.on} of {s.cap}</small>
        <div className="meter">
          <i style={{ width: `${Math.min(100, (s.on / s.cap) * 100)}%`, background: col }} />
        </div>
        <div className="grid2">
          <div><small>Sells per day</small><b>{s.avg.toFixed(1)} units</b></div>
          <div><small>Runs out in</small><b>{s.on ? d.toFixed(1) + ' days' : 'Empty now'}</b></div>
          <div><small>In the backroom</small><b>{s.back} units</b></div>
          <div><small>Sales, last 90 days</small><b>{money(s.rev)}</b></div>
        </div>
        {s.phantom && (
          <p className="sub">
            The system says {s.on} are here, but this item usually sells {s.avg.toFixed(1)} a day and hasn't sold in 3 days. It's probably empty, and the system won't reorder it until someone checks.
          </p>
        )}
        <div className="r3 big" style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          {t && canAct ? (
            taskActions(t, s, true, 'Mark restocked')
          ) : ordered ? (
            <span className="who">Ordered from warehouse{ordered.closedBy ? ` by ${nameOf(ordered.closedBy)}, ${when(ordered.closedAt)}` : ''}</span>
          ) : s.phantom ? (
            <span className="who">A check is already requested.</span>
          ) : (
            <button className="b" disabled={!!busy} onClick={() => run(`flag-${s.code}`, () => askForCheck(s, me, isManager))}>
              {busy === `flag-${s.code}` ? 'Saving…' : 'Shelf looks empty? Ask for a check'}
            </button>
          )}
        </div>
        {t?.assignee && <p className="who" style={{ marginTop: 8 }}>Assigned to {nameOf(t.assignee)}</p>}
        {t && <p className="who">Opened by {nameOf(t.createdBy)}, {when(t.createdAt)}</p>}
      </div>
    );
  }

  const setRole = (assoc: boolean) => {
    setPreview(assoc);
    setTab(assoc ? 'mine' : 'queue');
  };

  return (
    <section className="app" aria-label="Store floor">
      <div className="bar">
        <b>{data.storeName} · Floor</b>
        {isManager ? (
          <div className="seg" role="group" aria-label="View as">
            <button aria-pressed={!preview} onClick={() => setRole(false)}>Store manager</button>
            <button aria-pressed={preview} onClick={() => setRole(true)} disabled={!associates.length}>
              Associate ({associates[0]?.displayName ?? 'none'})
            </button>
          </div>
        ) : (
          <span className="me">{me.user?.displayName} · Associate</span>
        )}
      </div>
      <div className="kpis">
        {kpis.map(([l, v, sub, c]) => (
          <div className={`kpi ${c ?? ''}`} key={l}>
            <small>{l}</small>
            <strong>{v}</strong>
            <br />
            <em>{sub}</em>
          </div>
        ))}
      </div>
      <div className="main">
        <div id="stage" ref={stageRef}>
          <div className="ov tl" role="group" aria-label="Color shelves by">
            {([['status', "What's empty"], ['rev', 'Best sellers'], ['dos', 'Runs out soon']] as const).map(([m, l]) => (
              <button key={m} className="chip" aria-pressed={mode === m} onClick={() => setMode(m)}>{l}</button>
            ))}
          </div>
          <div className="ov tr">
            <button className="chip" onClick={() => store3d.current?.overview()}>Overview</button>
            <button className="chip" onClick={() => store3d.current?.fromAbove()}>From above</button>
            <button className="chip" aria-label="Previous aisle" onClick={() => setAisle(store3d.current?.walk(-1) ?? aisle)}>‹</button>
            <button className="chip" onClick={() => setAisle(store3d.current?.walk(0) ?? aisle)}>Walk aisle {aisle}</button>
            <button className="chip" aria-label="Next aisle" onClick={() => setAisle(store3d.current?.walk(1) ?? aisle)}>›</button>
          </div>
          <div className="legend">
            {LEGENDS[mode].map(([c, t]) => (
              <span key={t}><i style={{ background: c }} />{t}</span>
            ))}
            <span style={{ color: 'var(--sub)' }}>Gaps = empty space on the shelf</span>
          </div>
          <div id="tip" ref={tipRef} />
          {has3d !== 'ok' && (
            <p className="loading3d">{has3d === 'failed' ? "The 3D view couldn't start on this device. The lists still work." : 'Loading the 3D store…'}</p>
          )}
        </div>
        <aside className="side">
          <div className="tabs" role="tablist">
            {tabs.map(([k, l]) => (
              <button key={k} role="tab" aria-selected={k === curTab} onClick={() => setTab(k)}>{l}</button>
            ))}
          </div>
          <div className="pane">
            {actionError && <p className="err" role="alert">{actionError}</p>}
            {pane}
          </div>
        </aside>
      </div>
    </section>
  );
}
