import { date, entity, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/**
 * A fix to do on a shelf: restock, count (check), or a warehouse order.
 *
 * Server-side rules (not UI filters):
 * - read / update: managers see and change every task; anyone else only the
 *   tasks assigned to their own email.
 * - create: anyone signed in, but only stamped with their own email as
 *   createdBy (so "who created it" cannot be forged).
 * - delete: managers only.
 */
@entity()
@role('authenticated', ['read', 'update'], {
  policy: (claims, item) => isManager(claims).or(claims.email.eq(item.assignee)),
})
@role('authenticated', 'create', {
  policy: (claims, item) => claims.email.eq(item.createdBy),
})
@role('authenticated', 'delete', { policy: (claims) => isManager(claims) })
export class Task {
  @uuid() id!: string;
  /** Shelf code, e.g. A05-L-06-3 */
  @text({ min: 1, max: 20 }) shelfId!: string;
  /** restock | count | order */
  @text({ min: 1, max: 10 }) type!: string;
  /** open | done | ordered */
  @text({ min: 1, max: 10 }) status!: string;
  @text({ optional: true, max: 200 }) assignee?: string;
  @text({ min: 1, max: 200 }) createdBy!: string;
  @date() createdAt!: Date;
  @date({ optional: true }) closedAt?: Date;
  @text({ optional: true, max: 200 }) closedBy?: string;
}
