import { copyFileSync } from 'node:fs';
for (const [source, asset] of Object.entries({
  'chart.js/dist/chart.umd.min.js': 'chart.js',
  'chart.js/LICENSE.md': 'chart-license.md',
  '@fontsource-variable/inter/files/inter-latin-wght-normal.woff2': 'inter.woff2',
  '@fontsource-variable/inter/LICENSE': 'inter-license.txt',
})) copyFileSync('node_modules/' + source, 'static/vendor/' + asset);
