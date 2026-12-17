import { readFileSync } from 'node:fs';
import vm from 'node:vm';

export function loadDetect() {
  const ctx = { globalThis: {} };
  ctx.globalThis = ctx;
  vm.runInNewContext(readFileSync(new URL('../src/detect.js', import.meta.url), 'utf8'), ctx);
  return ctx.MeetDetect;
}
