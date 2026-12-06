/**
 * Browser-safe contracts shared by the data registration package and frontend.
 *
 * Keep each record shape aligned with its decorated runtime entity in
 * `@rayfin-app/data`. This package must stay isomorphic, so do not import the
 * decorated classes here.
 *
 * Every entity has a UUID `id` primary key (a Rayfin rule). Business keys such
 * as the shelf code `A05-L-06-3`, a product `sku` or a user's `email` are
 * ordinary fields next to it.
 */

export type Side = 'L' | 'R';
export type TaskType = 'restock' | 'count' | 'order';
export type TaskStatus = 'open' | 'done' | 'ordered';
export type SwapStatus = 'planned' | 'done' | 'cancelled';
export type AppRole = 'manager' | 'associate';

export interface StoreRecord {
  id: string;
  name: string;
}

export interface ProductRecord {
  id: string;
  sku: string;
  name: string;
  department: string;
  unitPrice: number;
}

export interface ShelfRecord {
  id: string;
  /** Human shelf code, e.g. A05-L-06-3 (aisle, side, bay, level). */
  code: string;
  aisle: number;
  side: string;
  bay: number;
  /** 1 = bottom … 5 = top. */
  level: number;
  department: string;
  capacity: number;
  sku: string;
  onHand: number;
  backroomQty: number;
  avgDailyUnits: number;
  revenue90d: number;
  needsCheck: boolean;
}

export interface TaskRecord {
  id: string;
  /** The shelf code (ShelfRecord.code). */
  shelfId: string;
  type: string;
  status: string;
  /** Email of the person it is assigned to, or null. */
  assignee?: string | null;
  createdBy: string;
  createdAt: Date;
  closedAt?: Date | null;
  closedBy?: string | null;
}

export interface SwapPlanRecord {
  id: string;
  fastShelfId: string;
  slowShelfId: string;
  estWeeklyGain: number;
  status: string;
  createdBy: string;
  createdAt: Date;
}

export interface AppUserRecord {
  id: string;
  email: string;
  displayName: string;
  role: string;
}

export type UniversalAppSchema = {
  Store: StoreRecord;
  Product: ProductRecord;
  Shelf: ShelfRecord;
  Task: TaskRecord;
  SwapPlan: SwapPlanRecord;
  AppUser: AppUserRecord;
};

export * from './store.js';
