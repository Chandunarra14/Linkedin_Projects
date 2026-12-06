import { entity, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/** The store. Everyone signed in can read it; only managers change it. */
@entity()
@role('authenticated', 'read')
@role('authenticated', ['create', 'update', 'delete'], { policy: (claims) => isManager(claims) })
export class Store {
  @uuid() id!: string;
  @text({ min: 1, max: 120 }) name!: string;
}
