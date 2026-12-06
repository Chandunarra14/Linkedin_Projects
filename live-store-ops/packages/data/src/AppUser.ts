import { entity, role, text, uuid } from '@microsoft/rayfin-core';
import { isManager } from './access.js';

/**
 * A team member and their role (manager | associate). The app reads the
 * signed-in user's row to decide which view to show. Everyone can read the
 * team list (managers need it to assign work); only managers change it.
 */
@entity()
@role('authenticated', 'read')
@role('authenticated', ['create', 'update', 'delete'], { policy: (claims) => isManager(claims) })
export class AppUser {
  @uuid() id!: string;
  @text({ min: 3, max: 200 }) email!: string;
  @text({ min: 1, max: 80 }) displayName!: string;
  /** manager | associate */
  @text({ min: 1, max: 12 }) role!: string;
}
