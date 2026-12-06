import { decimal, entity, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/** A product (synthetic catalogue). Read by all, changed by managers. */
@entity()
@role('authenticated', 'read')
@role('authenticated', ['create', 'update', 'delete'], { policy: (claims) => isManager(claims) })
export class Product {
  @uuid() id!: string;
  @text({ min: 1, max: 40 }) sku!: string;
  @text({ min: 1, max: 120 }) name!: string;
  @text({ min: 1, max: 60 }) department!: string;
  @decimal({ precision: 10, scale: 2 }) unitPrice!: number;
}
