import { defineConfig } from 'astro/config';

export default defineConfig({
  output: 'static',
  site: 'https://satsukiohta.dev',
  build: {
    // CSP がインラインの CSS を拒否するため、必ず外部ファイルに出力する。
    inlineStylesheets: 'never',
  },
});
