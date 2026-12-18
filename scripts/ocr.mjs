import { createWorker } from 'tesseract.js';
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const langPath = path.join(path.dirname(require.resolve('@tesseract.js-data/eng/package.json')), '4.0.0');
let worker;
try {
  worker = await createWorker('eng', 1, { langPath, cacheMethod: 'none', logger: () => {} });
  try {
    await worker.setParameters({
      tessedit_pageseg_mode: '3',
      preserve_interword_spaces: '1'
    });
  } catch {}
  const files = process.argv.slice(2).filter(Boolean);
  const texts = [];
  const confidences = [];
  for (const file of files) {
    const { data } = await worker.recognize(file);
    if (data?.text) texts.push(data.text);
    if (typeof data?.confidence === 'number') confidences.push(data.confidence);
  }
  const avgConfidence = confidences.length
    ? confidences.reduce((a, b) => a + b, 0) / confidences.length
    : 0;
  console.log(JSON.stringify({ text: texts.join('\n'), confidence: avgConfidence }));
} finally { if (worker) await worker.terminate(); }
