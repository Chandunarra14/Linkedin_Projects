import { date, decimal, entity, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/** A planned shelf swap (best seller to eye level). Read by all, managed by managers. */
@entity()
@role('authenticated', 'read')
@role('authenticated', ['create', 'update', 'delete'], { policy: (claims) => isManager(claims) })
export class SwapPlan {
  @uuid() id!: string;
  @text({ min: 1, max: 20 }) fastShelfId!: string;
  @text({ min: 1, max: 20 }) slowShelfId!: string;
  @decimal({ precision: 12, scale: 2 }) estWeeklyGain!: number;
  /** planned | done | cancelled */
  @text({ min: 1, max: 12 }) status!: string;
  @text({ min: 1, max: 200 }) createdBy!: string;
  @date() createdAt!: Date;
}
