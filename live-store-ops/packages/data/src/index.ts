/**
 * The app's Rayfin data schema (SQL database in Fabric).
 *
 * `UniversalAppSchema` in `@rayfin-app/shared` is what makes
 * `(await getRayfinClient()).data.<Entity>` typed, so keep it in step with
 * `schema` below. Access rules live on each entity; manager emails come from
 * config/access.json (see access.ts).
 */
import type { UniversalAppSchema } from '@rayfin-app/shared';
import { AppUser } from './AppUser.js';
import { Product } from './Product.js';
import { Shelf } from './Shelf.js';
import { Store } from './Store.js';
import { SwapPlan } from './SwapPlan.js';
import { Task } from './Task.js';

export type { UniversalAppSchema };
export { AppUser, Product, Shelf, Store, SwapPlan, Task };

export const schema = [Store, Product, Shelf, Task, SwapPlan, AppUser];
