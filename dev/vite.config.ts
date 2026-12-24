// For the tests and the development page only. The plugin itself is built by rollup.config.js.
import { fileURLToPath } from "node:url";

import { defineConfig } from "vitest/config";

const path = (relative: string) => fileURLToPath(new URL(relative, import.meta.url));

export default defineConfig({
  root: path("."),
  cacheDir: path("../node_modules/.vite"),
  resolve: {
    alias: [
      { find: /^@decky\/ui$/, replacement: path("standins/ui.tsx") },
      { find: /^@decky\/api$/, replacement: path("standins/api.ts") },
    ],
  },
  server: { host: "127.0.0.1", port: 5199, strictPort: true, fs: { allow: [path("..")] } },
  test: { root: path(".."), include: ["src/tests/**/*.test.{ts,tsx}"], restoreMocks: true },
});
