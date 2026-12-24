import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const fromFrontend = createRequire(resolve(root, "../../../frontend/package.json"));
const { build } = await import(pathToFileURL(fromFrontend.resolve("vite")));

await build({
  configFile: false,
  root,
  base: "/t26-fixture/",
  oxc: { jsx: { runtime: "automatic" } },
  resolve: {
    alias: [
      { find: /^react$/, replacement: fromFrontend.resolve("react") },
      { find: /^react-dom\/client$/, replacement: fromFrontend.resolve("react-dom/client") },
      { find: /^react\/jsx-runtime$/, replacement: fromFrontend.resolve("react/jsx-runtime") },
    ],
  },
  build: { outDir: process.argv[2], emptyOutDir: false },
});
