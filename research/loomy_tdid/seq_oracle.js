// Synthetic V8 radix-36 samples; no device or account data is involved.
const fs = require('fs');
const output = process.argv[2];
const bytes = new ArrayBuffer(8), view = new DataView(bytes);
function adjacent(value, direction) {
  view.setFloat64(0, value, false);
  const bits = view.getBigUint64(0, false) + BigInt(direction);
  view.setBigUint64(0, bits, false);
  return view.getFloat64(0, false);
}
const values = [0, 0.5, 0.1, Number.MIN_VALUE, 1 - Number.EPSILON];
let state = 8273645;
for (const scale of [36, 1296, 46656, 1679616]) {
  for (let i = 0; i < 256; i++) {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    const value = (1 + state % (scale - 1)) / scale;
    values.push(adjacent(value, -1), value, adjacent(value, 1));
  }
}
const rows = values.filter(v => v >= 0 && v < 1).map(value => ({value, fragment:value.toString(36).slice(2, 6)}));
fs.writeFileSync(output, JSON.stringify(rows), 'utf8');
process.stdout.write(`synthetic samples: ${rows.length}\n`);
