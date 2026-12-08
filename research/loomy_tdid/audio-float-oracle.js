// Synthetic Float32-to-string cases; no audio or device data is read.
const fs = require('fs');
const buffer = new ArrayBuffer(4), view = new DataView(buffer);
let state = 219847362;
const rows = [];
for (let i = 0; i < 12000; i++) {
  state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
  view.setUint32(0, state, true);
  const value = view.getFloat32(0, true);
  if (Number.isFinite(value)) rows.push({bits: state, result: String(value)});
}
fs.writeFileSync(process.argv[2], JSON.stringify(rows), 'utf8');
