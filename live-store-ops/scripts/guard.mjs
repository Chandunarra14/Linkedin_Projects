#!/usr/bin/env node
// scripts/guard.mjs: the only way this project talks to Fabric.
//
// It reads config/target.json, checks who the Rayfin CLI is signed in as,
// refuses blocked tenants, domains and workspaces, shows the account, tenant
// and workspace, and runs the Rayfin command only after you type "yes".
//
//   node scripts/guard.mjs check      show the sign-in and target, change nothing
//   node scripts/guard.mjs dev        rayfin dev (provisions a dev backend in the workspace)
//   node scripts/guard.mjs dry-run    rayfin up --dry-run (no changes)
//   node scripts/guard.mjs deploy     rayfin up
//   node scripts/guard.mjs db-apply   rayfin up db apply
//   node scripts/guard.mjs status     rayfin up status (read-only)
//   Extra flags are passed to Rayfin, e.g. `node scripts/guard.mjs dev --yes`.

import { spawnSync, spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const CONFIG = join(ROOT, 'config', 'target.json');
const RAYFIN = join(ROOT, 'node_modules', '.bin', process.platform === 'win32' ? 'rayfin.cmd' : 'rayfin');

function fail(message) {
  console.error(`\nSTOPPED: ${message}\n`);
  process.exit(1);
}

function loadTarget() {
  if (!existsSync(CONFIG)) fail(`config/target.json is missing. Copy config/target.example.json and fill it in.`);
  const t = JSON.parse(readFileSync(CONFIG, 'utf8'));
  for (const key of ['tenantId', 'workspaceName', 'accountDomain']) {
    if (!t[key] || String(t[key]).includes('<')) fail(`config/target.json: "${key}" is not filled in.`);
  }
  t.blocked = { tenantIds: [], emailDomains: [], workspacePatterns: [], ...(t.blocked || {}) };
  return t;
}

function rayfin(args, opts = {}) {
  return spawnSync(RAYFIN, args, { cwd: ROOT, encoding: 'utf8', shell: process.platform === 'win32', ...opts });
}

function signedIn() {
  const json = rayfin(['login', 'status', '--json']);
  let tenant = '';
  const jsonLine = `${json.stdout}\n${json.stderr}`.split('\n').find((l) => l.trim().startsWith('{'));
  try { tenant = JSON.parse(jsonLine || '{}').tenant || ''; } catch { /* handled below */ }
  // The JSON form has no user, so read it from the plain form (printed to stderr).
  const plain = rayfin(['login', 'status']);
  const text = `${plain.stdout}\n${plain.stderr}`;
  const user = (text.match(/User:\s*(\S+)/) || [])[1] || '';
  const expired = /expired|unavailable|Not signed in/i.test(text);
  return { tenant, user, expired };
}

function workspaceFromEnv() {
  const env = join(ROOT, 'rayfin', '.env');
  if (!existsSync(env)) return '';
  const m = readFileSync(env, 'utf8').match(/^RAYFIN_WORKSPACE_NAME="?([^"\r\n]*)"?/m);
  return m ? m[1] : '';
}

function check(t) {
  const who = signedIn();
  const envWorkspace = workspaceFromEnv();
  const domain = who.user.split('@')[1]?.toLowerCase() || '';
  const lines = [
    ['Signed-in account', who.user || '(not signed in)'],
    ['Signed-in tenant', who.tenant || '(unknown)'],
    ['Target tenant', `${t.tenantId} (${t.tenantLabel || 'from config'})`],
    ['Target workspace', t.workspaceName],
    ['Workspace in rayfin/.env', envWorkspace || '(not set)'],
  ];
  console.log('\nFabric target check (config/target.json)');
  for (const [k, v] of lines) console.log(`  ${k.padEnd(26)} ${v}`);

  const lower = (a) => a.map((x) => String(x).toLowerCase());
  if (!who.user || !who.tenant || who.expired) fail('The Rayfin CLI is not signed in. Run: npx rayfin login --tenant ' + t.tenantId);
  if (lower(t.blocked.tenantIds).includes(who.tenant.toLowerCase())) fail(`signed in to a BLOCKED tenant (${who.tenant}). Run "npx rayfin logout".`);
  if (lower(t.blocked.emailDomains).includes(domain)) fail(`signed in with a BLOCKED account domain (${domain}). Run "npx rayfin logout".`);
  for (const name of [t.workspaceName, envWorkspace]) {
    for (const p of t.blocked.workspacePatterns) {
      if (name && new RegExp(p, 'i').test(name)) fail(`workspace "${name}" matches a blocked pattern (${p}).`);
    }
  }
  if (who.tenant.toLowerCase() !== t.tenantId.toLowerCase()) fail(`signed-in tenant ${who.tenant} is not the target tenant ${t.tenantId}.`);
  if (domain !== t.accountDomain.toLowerCase()) fail(`signed-in account domain "${domain}" is not "${t.accountDomain}".`);
  if (envWorkspace && envWorkspace !== t.workspaceName) fail(`rayfin/.env points at workspace "${envWorkspace}", config says "${t.workspaceName}".`);
  console.log('  Result                     OK: matches config, nothing blocked\n');
}

async function confirm(what) {
  console.log(`About to run: ${what}`);
  const rl = createInterface({ input: process.stdin, output: process.stdout, terminal: process.stdin.isTTY });
  const answer = await new Promise((res) => {
    rl.question('Type "yes" to continue: ', (a) => res(a));
    rl.on('close', () => res(''));
  });
  rl.close();
  if (answer.trim() !== 'yes') fail('not confirmed (you did not type "yes"). Nothing was changed.');
}

function run(args) {
  console.log(`\n> rayfin ${args.join(' ')}\n`);
  const child = spawn(RAYFIN, args, { cwd: ROOT, stdio: 'inherit', shell: process.platform === 'win32' });
  child.on('exit', (code) => process.exit(code ?? 1));
}

const t = loadTarget();
const target = ['--tenant', t.tenantId, '--workspace', `"${t.workspaceName}"`];
const COMMANDS = {
  check: null,
  status: { args: ['up', 'status'], confirm: false },
  'dry-run': { args: ['up', '--dry-run', '--verbose', ...target, '--item-name', t.itemName], confirm: false },
  dev: { args: ['dev', ...target], confirm: true },
  deploy: { args: ['up', ...target, '--item-name', t.itemName], confirm: true },
  'db-apply': { args: ['up', 'db', 'apply'], confirm: true },
};

const name = process.argv[2] || 'check';
// Extra Rayfin flags after the command are passed through, e.g. `dev --yes`
// to let Rayfin create the app item without its own interactive prompt.
const extra = process.argv.slice(3);
if (!(name in COMMANDS)) fail(`unknown command "${name}". Use one of: ${Object.keys(COMMANDS).join(', ')}`);
check(t);
const cmd = COMMANDS[name];
if (cmd) {
  const args = [...cmd.args, ...extra];
  if (cmd.confirm) await confirm(`rayfin ${args.join(' ')}  ->  tenant ${t.tenantId}, workspace "${t.workspaceName}"`);
  run(args);
}
