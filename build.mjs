import { copyFileSync, mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = dirname(fileURLToPath(import.meta.url));
mkdirSync(resolve(root, 'static/vendor'), { recursive: true });

for (const [source, asset] of Object.entries({
  'chart.js/dist/chart.umd.min.js': 'chart.js',
  'chart.js/LICENSE.md': 'chart-license.md',
  '@fontsource-variable/inter/files/inter-latin-wght-normal.woff2': 'inter.woff2',
  '@fontsource-variable/inter/LICENSE': 'inter-license.txt',
})) {
  copyFileSync(resolve(root, 'node_modules', source), resolve(root, 'static/vendor', asset));
}
