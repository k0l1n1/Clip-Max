// Share the studio palette with handwritten CSS and the canvas chart.
const colors = {
  ink: '#09070b',
  rail: '#0e0a10',
  panel: '#120d14',
  well: '#1c171f',
  control: '#28212b',
  raised: '#3c303e',
  line: '#4c404f',
  edge: '#78687a',
  canvas: '#39343a',
  haze: '#60515e',
  bloom: '#85677e',
  paper: '#fcf8fb',
  copy: '#eee6ed',
  secondary: '#d9cfd9',
  muted: '#bdb1bf',
  petal: '#f6ceea',
  accent: '#e4b0d9',
  orchid: '#c08db6',
  plum: '#704b69',
  positive: '#8fd8b2',
  caution: '#f2cda6',
  danger: '#ffb2c3',
  live: '#9c3557',
  wine: '#792440',
};

module.exports = {
  theme: { extend: { colors } },
  plugins: [
    ({ addBase }) => addBase({
      ':root': Object.fromEntries(Object.entries(colors).map(([key, value]) => ['--' + key, value])),
    }),
  ],
};
