// Synthetic V8 reference for the observed 256-frame comparison.
const fs = require('fs');
let state = 837261;
const rows = [];
for (let j = 0; j < 128; j++) {
  const samples = new Float32Array(256);
  for (let i = 0; i < samples.length; i++) {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    samples[i] = (state / 0x100000000) * 2 - 1;
  }
  let count = 0, total = 0;
  for (let i = 0; i < samples.length; i++) {
    const difference = Math.round(32767 * samples[i]) - Math.round(32767 * Math.sin(2 * Math.PI * 440 * i / 44100));
    if (difference !== 0) { count++; total += Math.abs(difference); }
  }
  rows.push({samples: Array.from(samples), result: `256,${count},${total}`});
}
fs.writeFileSync(process.argv[2], JSON.stringify(rows), 'utf8');
