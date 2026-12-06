/**
 * The live 3D store floor (three.js), ported from prototype.html.
 *
 * One InstancedMesh holds every shelf board and one holds every product facing,
 * so 1,000 shelves render in a handful of draw calls. The scene only re-renders
 * when something changes (camera move, data, colour mode, hover).
 */
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { DEPTS, NA, NB, NL, ST, status, type Slot } from '@rayfin-app/shared';

import type { ColorMode } from './legend';

export type { ColorMode };

const BAY_W = 1.2, LEVEL_H = 0.44, BASE_H = 0.2, DEPTH = 0.55, WALK = 2.3, PITCH = WALK + 2 * DEPTH, FAC = 4;
const LEN = NB * BAY_W, HGT = BASE_H + NL * LEVEL_H + 0.08;
const ax = (a: number) => (a - 1) * PITCH;
const gx = (s: { aisle: number; side: number }) => ax(s.aisle) + (s.side ? 1 : -1) * (WALK / 2 + DEPTH / 2);
const fd = (side: number) => (side ? -1 : 1);
const zOf = (bay: number) => LEN / 2 - (bay - 0.5) * BAY_W;
const CX = ax(NA) / 2 + ax(1) / 2, W = (NA - 1) * PITCH + 2 * (WALK / 2 + DEPTH);
// The prototype used three r128, which had no colour management and dimmer
// light units. These keep the same look on current three.js.
const LIGHT = Math.PI;


interface Pose { pos: THREE.Vector3; tg: THREE.Vector3 }

export class Store3D {
  onPick: (i: number) => void = () => {};
  private renderer: THREE.WebGLRenderer;
  private scene = new THREE.Scene();
  private camera = new THREE.PerspectiveCamera(42, 1, 0.1, 400);
  private controls: OrbitControls;
  private prod!: THREE.InstancedMesh;
  private boards!: THREE.InstancedMesh;
  private facSlot: number[] = [];
  private hoverBox!: THREE.LineSegments;
  private selGroup = new THREE.Group();
  private needs = true;
  private tween: { a: THREE.Vector3; at: THREE.Vector3; p: Pose; t0: number } | null = null;
  private raf = 0;
  private ro: ResizeObserver;
  private slots: Slot[] = [];
  private mode: ColorMode = 'status';
  private sel: number[] = [];
  aisleCur = 0;

  constructor(private stage: HTMLElement, private tip: HTMLElement, slots: Slot[]) {
    THREE.ColorManagement.enabled = false;
    this.slots = slots;
    const r = (this.renderer = new THREE.WebGLRenderer({ antialias: true }));
    r.outputColorSpace = THREE.LinearSRGBColorSpace;
    r.setPixelRatio(Math.min(devicePixelRatio || 1, 2));
    r.shadowMap.enabled = true;
    stage.prepend(r.domElement);
    const scene = this.scene;
    scene.background = new THREE.Color(getComputedStyle(stage).backgroundColor);
    scene.add(new THREE.HemisphereLight(0xffffff, 0x9aa3b0, 0.8 * LIGHT));
    const sun = new THREE.DirectionalLight(0xffffff, 0.65 * LIGHT);
    sun.position.set(CX + 14, 30, 18);
    sun.target.position.set(CX, 0, 0);
    sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    Object.assign(sun.shadow.camera, { left: -30, right: 30, top: 30, bottom: -30, near: 1, far: 90 });
    scene.add(sun, sun.target);
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(W + 16, LEN + 22), new THREE.MeshStandardMaterial({ color: 0xe4e8ee, roughness: 0.95 }));
    floor.rotation.x = -Math.PI / 2;
    floor.position.set(CX, 0, -2);
    floor.receiveShadow = true;
    scene.add(floor);

    // backroom wall + sign
    const br = new THREE.Mesh(new THREE.BoxGeometry(W + 4, 2.6, 0.3), new THREE.MeshStandardMaterial({ color: 0x9aa3b0, roughness: 0.8 }));
    br.position.set(CX, 1.3, -LEN / 2 - 4);
    br.castShadow = br.receiveShadow = true;
    scene.add(br);
    const bsign = sign('B', 'Backroom · doors to dock', '#14171c', '#ffd23f');
    bsign.position.set(CX, 3.4, -LEN / 2 - 3.8);
    bsign.scale.set(5.2, 1.3, 1);
    scene.add(bsign);

    const fm = new THREE.MeshStandardMaterial({ color: 0xaeb6c2, roughness: 0.6, metalness: 0.2 });
    const bm = new THREE.MeshStandardMaterial({ color: 0x6b7482, roughness: 0.8 });
    const NG = NA * 2, m4 = new THREE.Matrix4();
    const backs = new THREE.InstancedMesh(new THREE.BoxGeometry(0.05, HGT, LEN), fm, NG);
    const kicks = new THREE.InstancedMesh(new THREE.BoxGeometry(DEPTH, BASE_H, LEN), bm, NG);
    const ups = new THREE.InstancedMesh(new THREE.BoxGeometry(DEPTH, HGT, 0.05), fm, NG * (NB + 1));
    let g = 0, u = 0;
    for (let a = 1; a <= NA; a++)
      for (let side = 0; side < 2; side++) {
        const x = gx({ aisle: a, side });
        backs.setMatrixAt(g, m4.makeTranslation(x - fd(side) * (DEPTH / 2 - 0.025), HGT / 2, 0));
        kicks.setMatrixAt(g, m4.makeTranslation(x, BASE_H / 2, 0));
        g++;
        for (let b = 0; b <= NB; b++) ups.setMatrixAt(u++, m4.makeTranslation(x, HGT / 2, LEN / 2 - b * BAY_W));
      }
    [backs, kicks, ups].forEach((m) => {
      m.castShadow = m.receiveShadow = true;
      scene.add(m);
    });

    this.boards = new THREE.InstancedMesh(new THREE.BoxGeometry(DEPTH - 0.04, 0.035, BAY_W - 0.06), new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.7 }), NA * 2 * NB * NL);
    this.boards.receiveShadow = true;
    this.prod = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.55 }), NA * 2 * NB * NL * FAC);
    this.prod.castShadow = this.prod.receiveShadow = true;
    scene.add(this.boards, this.prod, this.selGroup);
    this.placeAll();

    for (let a = 1; a <= NA; a++) {
      const sp = sign(String(a), DEPTS[a - 1][0]);
      sp.position.set(ax(a), HGT + 0.85, LEN / 2 + 0.3);
      scene.add(sp);
    }

    this.hoverBox = new THREE.LineSegments(new THREE.EdgesGeometry(new THREE.BoxGeometry(1, 1, 1)), new THREE.LineBasicMaterial({ color: 0x14171c, depthTest: false }));
    this.hoverBox.renderOrder = 9;
    this.hoverBox.visible = false;
    scene.add(this.hoverBox);

    const c = (this.controls = new OrbitControls(this.camera, r.domElement));
    c.enableDamping = true;
    c.dampingFactor = 0.12;
    c.maxPolarAngle = Math.PI / 2 - 0.05;
    c.minDistance = 2;
    c.maxDistance = 90;
    c.addEventListener('change', () => (this.needs = true));

    this.ro = new ResizeObserver(() => {
      const w = stage.clientWidth, h = stage.clientHeight;
      r.setSize(w, h);
      this.camera.aspect = w / h;
      this.camera.updateProjectionMatrix();
      this.needs = true;
    });
    this.ro.observe(stage);
    this.setPose(this.fitPose(new THREE.Vector3(0.55, 0.8, 0.75)));
    this.bindPointer();
    const loop = () => {
      this.raf = requestAnimationFrame(loop);
      c.update();
      if (this.tween) this.stepTween();
      if (this.needs || this.tween) {
        this.needs = false;
        r.render(scene, this.camera);
      }
    };
    loop();
  }

  dispose() {
    cancelAnimationFrame(this.raf);
    this.ro.disconnect();
    this.controls.dispose();
    this.renderer.dispose();
    this.renderer.domElement.remove();
  }

  /** New shelf data (same 1,000 positions, new stock). */
  setSlots(slots: Slot[]) {
    this.slots = slots;
    this.placeAll();
  }
  setMode(mode: ColorMode) {
    this.mode = mode;
    this.paint();
  }
  setSelection(sel: number[]) {
    this.sel = sel;
    this.paint();
  }

  private slotBox(s: Slot) {
    const top = BASE_H + (s.level - 1) * LEVEL_H + 0.035;
    return { c: new THREE.Vector3(gx(s), top + (LEVEL_H - 0.07) / 2, zOf(s.bay)), s: new THREE.Vector3(DEPTH, LEVEL_H - 0.05, BAY_W - 0.06) };
  }

  private placeAll() {
    const m4 = new THREE.Matrix4(), q = new THREE.Quaternion(), p = new THREE.Vector3(), sc = new THREE.Vector3();
    const fw = (BAY_W - 0.1) / FAC;
    let fi = 0;
    this.facSlot = [];
    this.boards.count = this.slots.length;
    this.prod.count = this.slots.length * FAC;
    this.slots.forEach((s, i) => {
      const x = gx(s), z = zOf(s.bay), by = BASE_H + (s.level - 1) * LEVEL_H + 0.0175;
      this.boards.setMatrixAt(i, m4.makeTranslation(x, by, z));
      const fill = s.on / s.cap, shown = s.on <= 0 ? 0 : Math.max(1, Math.round(Math.min(1, fill) * FAC));
      const h = (LEVEL_H - 0.07) * (0.62 + 0.3 * (((s.i * 37) % 10) / 10)), d = (DEPTH - 0.1) * 0.85;
      for (let f = 0; f < FAC; f++) {
        const vis = f < shown;
        p.set(x + fd(s.side) * ((DEPTH - 0.04) / 2 - d / 2), by + 0.0175 + h / 2, z - fd(s.side) * (-(BAY_W - 0.1) / 2 + fw * (f + 0.5)));
        sc.set(vis ? d : 1e-4, vis ? h : 1e-4, vis ? fw * 0.88 : 1e-4);
        this.prod.setMatrixAt(fi, m4.compose(p, q, sc));
        this.facSlot[fi] = i;
        fi++;
      }
    });
    this.boards.instanceMatrix.needsUpdate = this.prod.instanceMatrix.needsUpdate = true;
    this.boards.computeBoundingSphere();
    this.prod.computeBoundingSphere();
    this.paint();
  }

  private colorOf(s: Slot, ranks: Map<number, number>): string {
    const st = status(s);
    if (this.mode === 'status') return { oos: '#d7263d', low: '#f08c00', phantom: '#7b5cff', ok: '#5fae86' }[st];
    if (this.mode === 'dos') {
      const d = s.on / Math.max(s.avg, 0.01);
      return s.on === 0 ? '#d7263d' : d < 2 ? '#f08c00' : d < 6 ? '#f6c445' : '#2f9e6e';
    }
    const t = ranks.get(s.i) ?? 0, lo = new THREE.Color('#e4572e'), mi = new THREE.Color('#f6c445'), hi = new THREE.Color('#2f9e6e');
    return '#' + (t < 0.5 ? lo.lerp(mi, t * 2) : mi.lerp(hi, (t - 0.5) * 2)).getHexString();
  }

  private paint() {
    if (!this.slots.length) return;
    const order = [...this.slots].sort((a, b) => a.rev - b.rev);
    const ranks = new Map(order.map((s, k) => [s.i, k / Math.max(1, order.length - 1)]));
    const c = new THREE.Color(), dim = new THREE.Color('#dfe3e8'), selSet = new Set(this.sel);
    const cols = this.slots.map((s) => {
      const col = new THREE.Color(this.colorOf(s, ranks));
      if (this.sel.length && !selSet.has(s.i)) col.lerp(dim, 0.55);
      return col;
    });
    for (let fi = 0; fi < this.facSlot.length; fi++) this.prod.setColorAt(fi, cols[this.facSlot[fi]]);
    this.slots.forEach((s, i) => {
      c.set(s.on === 0 ? '#d7263d' : '#d3d8df');
      this.boards.setColorAt(i, c);
    });
    this.prod.instanceColor!.needsUpdate = this.boards.instanceColor!.needsUpdate = true;
    this.selGroup.clear();
    this.sel.forEach((i) => {
      const s = this.slots[i];
      if (!s) return;
      const b = this.slotBox(s);
      const m = new THREE.Mesh(new THREE.BoxGeometry(b.s.x + 0.08, b.s.y + 0.08, b.s.z + 0.08), new THREE.MeshBasicMaterial({ color: 0xffd23f, transparent: true, opacity: 0.35, depthWrite: false }));
      m.position.copy(b.c);
      this.selGroup.add(m);
      const e = new THREE.LineSegments(new THREE.EdgesGeometry(m.geometry), new THREE.LineBasicMaterial({ color: 0x14171c, depthTest: false }));
      e.position.copy(b.c);
      e.renderOrder = 10;
      this.selGroup.add(e);
    });
    this.needs = true;
  }

  private pick(e: PointerEvent): number {
    const r = this.renderer.domElement.getBoundingClientRect();
    const v = new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, (-(e.clientY - r.top) / r.height) * 2 + 1);
    const ray = new THREE.Raycaster();
    ray.setFromCamera(v, this.camera);
    const h = ray.intersectObjects([this.prod, this.boards], false)[0];
    if (!h || h.instanceId === undefined) return -1;
    return h.object === this.prod ? this.facSlot[h.instanceId] : h.instanceId;
  }

  private bindPointer() {
    const el = this.renderer.domElement, tip = this.tip, stage = this.stage;
    let down: [number, number] | null = null, last = -2;
    el.addEventListener('pointermove', (e) => {
      if (e.buttons) {
        tip.style.display = 'none';
        return;
      }
      const i = this.pick(e);
      el.style.cursor = i >= 0 ? 'pointer' : 'grab';
      if (i >= 0) {
        const s = this.slots[i], b = this.slotBox(s), r = stage.getBoundingClientRect();
        if (i !== last) {
          this.hoverBox.position.copy(b.c);
          this.hoverBox.scale.copy(b.s);
          this.hoverBox.visible = true;
          this.needs = true;
        }
        tip.replaceChildren();
        const name = document.createElement('b');
        name.textContent = s.name;
        tip.append(name, document.createElement('br'), `${ST[status(s)]} · ${s.on} of ${s.cap} on shelf`, document.createElement('br'), `${s.back} in the backroom`);
        tip.style.display = 'block';
        tip.style.left = Math.min(e.clientX - r.left + 14, r.width - 230) + 'px';
        tip.style.top = Math.min(e.clientY - r.top + 14, r.height - 80) + 'px';
      } else if (last >= 0) {
        this.hoverBox.visible = false;
        tip.style.display = 'none';
        this.needs = true;
      }
      last = i;
    });
    el.addEventListener('pointerleave', () => {
      this.hoverBox.visible = false;
      tip.style.display = 'none';
      this.needs = true;
      last = -2;
    });
    el.addEventListener('pointerdown', (e) => (down = [e.clientX, e.clientY]));
    el.addEventListener('pointerup', (e) => {
      if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 5) return;
      this.onPick(this.pick(e));
    });
  }

  // ---------- camera ----------
  private fitPose(dir: THREE.Vector3): Pose {
    const tg = new THREE.Vector3(CX, HGT * 0.3, -1), d = dir.clone().normalize(), up = new THREE.Vector3(0, 1, 0);
    const right = new THREE.Vector3().crossVectors(up, d).normalize();
    if (right.lengthSq() < 1e-6) right.set(1, 0, 0);
    const cu = new THREE.Vector3().crossVectors(d, right).normalize();
    const vh = THREE.MathUtils.degToRad(this.camera.fov / 2), hh = Math.atan(Math.tan(vh) * (this.camera.aspect || 1.6));
    let dist = 1;
    for (const sx of [-1, 1])
      for (const sy of [0, 1])
        for (const sz of [-1, 1]) {
          const c = new THREE.Vector3(CX + (sx * W) / 2, sy * (HGT + 1.2), sz < 0 ? -LEN / 2 - 4.2 : LEN / 2 + 0.6).sub(tg);
          dist = Math.max(dist, Math.max(Math.abs(c.dot(right)) / Math.tan(hh), Math.abs(c.dot(cu)) / Math.tan(vh)) + c.dot(d));
        }
    return { pos: tg.clone().addScaledVector(d, dist * 0.9), tg };
  }
  private setPose(p: Pose) {
    this.camera.position.copy(p.pos);
    this.controls.target.copy(p.tg);
    this.controls.update();
    this.needs = true;
  }
  private fly(p: Pose) {
    this.tween = { a: this.camera.position.clone(), at: this.controls.target.clone(), p, t0: performance.now() };
  }
  private stepTween() {
    const tw = this.tween!;
    let t = Math.min(1, (performance.now() - tw.t0) / 750);
    t = t < 0.5 ? 4 * t ** 3 : 1 - (-2 * t + 2) ** 3 / 2;
    this.camera.position.lerpVectors(tw.a, tw.p.pos, t);
    this.controls.target.lerpVectors(tw.at, tw.p.tg, t);
    if (t >= 1) this.tween = null;
  }
  overview() {
    this.fly(this.fitPose(new THREE.Vector3(0.55, 0.8, 0.75)));
  }
  fromAbove() {
    this.fly(this.fitPose(new THREE.Vector3(0, 1, 0.02)));
  }
  flyToSlot(i: number) {
    const s = this.slots[i];
    if (!s) return;
    const b = this.slotBox(s), x = ax(s.aisle) + fd(s.side) * 0.95;
    this.fly({ pos: new THREE.Vector3(x, 2.1, b.c.z + 2.8), tg: b.c.clone() });
  }
  /** Walk an aisle; returns the 1-based aisle number now shown. */
  walk(step: number): number {
    this.aisleCur = (this.aisleCur + step + NA) % NA;
    const x = ax(this.aisleCur + 1);
    this.fly({ pos: new THREE.Vector3(x, 1.75, LEN / 2 + 3.4), tg: new THREE.Vector3(x, 1.05, -LEN / 2) });
    return this.aisleCur + 1;
  }
}

function sign(num: string, text: string, bg = '#14171c', dot = '#ffd23f') {
  const c = document.createElement('canvas');
  c.width = 512;
  c.height = 150;
  const x = c.getContext('2d')!;
  x.fillStyle = bg;
  x.beginPath();
  x.moveTo(24, 0);
  x.arcTo(512, 0, 512, 150, 24);
  x.arcTo(512, 150, 0, 150, 24);
  x.arcTo(0, 150, 0, 0, 24);
  x.arcTo(0, 0, 512, 0, 24);
  x.fill();
  x.fillStyle = dot;
  x.beginPath();
  x.arc(76, 75, 50, 0, 7);
  x.fill();
  x.fillStyle = '#14171c';
  x.font = '800 58px Archivo, Arial';
  x.textAlign = 'center';
  x.textBaseline = 'middle';
  x.fillText(num, 76, 78);
  x.fillStyle = '#fff';
  x.textAlign = 'left';
  let fs = 50;
  x.font = `700 ${fs}px Archivo, Arial`;
  while (x.measureText(text).width > 370 && fs > 26) {
    fs -= 2;
    x.font = `700 ${fs}px Archivo, Arial`;
  }
  x.fillText(text, 142, 78);
  const t = new THREE.CanvasTexture(c);
  t.anisotropy = 4;
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: t, depthWrite: false }));
  sp.scale.set(3.4, 1, 1);
  return sp;
}
