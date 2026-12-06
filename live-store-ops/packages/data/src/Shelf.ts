import { boolean, decimal, entity, int, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/**
 * One shelf position (aisle, side, bay, level) and what is on it.
 *
 * Everyone signed in can read shelves and update them, because associates
 * record restocks and shelf checks. Row policies can't limit an update to
 * certain columns per person, so this is the one entity associates can write
 * beyond their own tasks. Only managers create or delete shelves.
 */
@entity()
@role('authenticated', ['read', 'update'])
@role('authenticated', ['create', 'delete'], { policy: (claims) => isManager(claims) })
export class Shelf {
  @uuid() id!: string;
  /** e.g. A05-L-06-3 */
  @text({ min: 1, max: 20 }) code!: string;
  @int() aisle!: number;
  @text({ min: 1, max: 1 }) side!: string;
  @int() bay!: number;
  /** 1 = bottom … 5 = top */
  @int() level!: number;
  @text({ min: 1, max: 60 }) department!: string;
  @int() capacity!: number;
  @text({ min: 1, max: 40 }) sku!: string;
  @int() onHand!: number;
  @int() backroomQty!: number;
  @decimal({ precision: 10, scale: 2 }) avgDailyUnits!: number;
  @decimal({ precision: 12, scale: 2 }) revenue90d!: number;
  @boolean({ default: false }) needsCheck!: boolean;
}
