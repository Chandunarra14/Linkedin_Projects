#!/usr/bin/env node
// Generates the synthetic store offline (no Fabric calls) and prints what the
// in-app "Load sample store" button writes. Use --json to dump the rows.
// Run `npm run build` first so packages/shared/dist exists.
import { existsSync, readFileSync } from 'node:fs';
import { generateStore, risk, status } from '../packages/shared/dist/index.js';

const accessFile = new URL('../config/access.json', import.meta.url);
const access = existsSync(accessFile) ? JSON.parse(readFileSync(accessFile, 'utf8')) : { users: [] };
const g = generateStore(access.storeName);
const count = (st) => g.slots.filter((s) => status(s) === st).length;
const lost = g.slots.filter((s) => s.on === 0).reduce((t, s) => t + s.avg * s.price, 0);

if (process.argv.includes('--json')) {
  console.log(JSON.stringify(g, null, 2));
} else {
  const top = g.slots.find((s) => s.code === g.tasks[0].code);
  console.log(`Store:            ${g.storeName} (synthetic)`);
  console.log(`Shelves:          ${g.slots.length} (${new Set(g.slots.map((s) => s.aisle)).size} aisles x 2 sides x 10 bays x 5 levels)`);
  console.log(`Products:         ${new Set(g.slots.map((s) => s.sku)).size}`);
  console.log(`Empty:            ${count('oos')}`);
  console.log(`Running low:      ${count('low')}`);
  console.log(`Needs a check:    ${count('phantom')}`);
  console.log(`Open tasks:       ${g.tasks.length} (${g.tasks.filter((t) => t.type === 'count').length} checks)`);
  console.log(`Sales lost / day: $${Math.round(lost).toLocaleString('en-US')}`);
  console.log(`Top fix:          ${top.code} ${top.name} ($${risk(top).toFixed(2)}/day)`);
  console.log(`Users:            ${access.users.map((u) => `${u.displayName} (${u.role})`).join(', ') || '(config/access.json missing)'}`);
}
