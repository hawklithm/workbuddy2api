// Synthetic V8 number serialization fixtures; the hex value is an IEEE-754 bit pattern.
const fs = require('fs');
const bytes = new ArrayBuffer(8), view = new DataView(bytes);
let state = 2718281828;
const rows = [];
function add(value) {
  if (!Number.isFinite(value)) return;
  view.setFloat64(0, value, false);
  const hex = view.getBigUint64(0, false).toString(16).padStart(16, '0');
  rows.push({hex, output:JSON.stringify(value)});
}
for (const v of [0, -0, 0.1, 0.5, 1e-7, 1e-6, 1e20, 1e21, -1e21, Number.MIN_VALUE, Number.MAX_VALUE]) add(v);
for (let i = 0; i < 10000; i++) {
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  view.setUint32(0, state, false);
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  view.setUint32(4, state, false);
  add(view.getFloat64(0, false));
}
for (let i = 0; i < 10000; i++) {
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  add((state / 0x100000000 + 1) * 10 ** (15 + i % 6));
}
for (let i = 0; i < 100000; i++) {
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  const high = BigInt(state);
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  const value = (high << 32n) | BigInt(state);
  add(Number(value % 1000000000000000000000n));
}
fs.writeFileSync(process.argv[2], JSON.stringify(rows), 'utf8');
process.stdout.write(`synthetic finite numbers: ${rows.length}\n`);
