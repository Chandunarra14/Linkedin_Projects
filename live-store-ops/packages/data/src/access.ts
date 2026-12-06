/**
 * Who may do what, read from config/access.json at schema-build time.
 *
 * Rayfin row policies can only compare the caller's token claims (sub, email,
 * role) with fields on the same row or with fixed values. They cannot look up
 * another table. So the managers listed in config/access.json are compiled into
 * the policies below as fixed email values. The same file seeds the AppUser
 * table, which is where the app reads each user's role for the UI.
 *
 * After changing roles in config/access.json, re-apply the schema
 * (`npm run fabric:db-apply`) so the server rules match the AppUser rows.
 */
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { ClaimsDsl, PolicyExpression } from '@microsoft/rayfin-core';

interface AccessFile {
  users: { email: string; displayName: string; role: string }[];
}

/**
 * Find the project's config/access.json. The Rayfin CLI may import a copy of
 * this module from a temp folder, so search upward from both the module and
 * the working directory for the folder that holds rayfin/rayfin.yml.
 */
function findAccessFile(): string | null {
  for (const start of [dirname(fileURLToPath(import.meta.url)), process.cwd()]) {
    for (let dir = start; ; dir = dirname(dir)) {
      if (existsSync(join(dir, 'rayfin', 'rayfin.yml'))) {
        const f = join(dir, 'config', 'access.json');
        if (existsSync(f)) return f;
        break;
      }
      if (dirname(dir) === dir) break;
    }
  }
  return null;
}

const file = findAccessFile();
if (!file) {
  throw new Error('config/access.json is missing. Copy config/access.example.json to config/access.json and list your users.');
}
const access = JSON.parse(readFileSync(file, 'utf8')) as AccessFile;

/** Manager emails, lower-cased (fail closed if there are none). */
export const MANAGERS = access.users
  .filter((u) => u.role === 'manager')
  .map((u) => u.email.trim().toLowerCase());
if (MANAGERS.length === 0) {
  throw new Error('config/access.json must list at least one user with role "manager".');
}

/** True when the caller is one of the configured managers. */
export function isManager(claims: ClaimsDsl): PolicyExpression {
  return MANAGERS.slice(1).reduce<PolicyExpression>(
    (expr, email) => expr.or(claims.email.eq(email)),
    claims.email.eq(MANAGERS[0]),
  );
}
