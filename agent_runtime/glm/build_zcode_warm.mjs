// Bundle the TerminalWorld-MM resident host (zcode_warm.ts) with exactly the
// esbuild settings ZCode's own CLI build uses (aliases, externals, the Zod
// de-duplication plugin, Node target), so the host runs the same code as
// dist/zcode.cjs. Run from the ZCode CLI package directory after
// `pnpm --filter @zcode/cli... build`, with zcode_warm.ts copied to
// src/tw-mm-warm.ts.
import { resolve } from "node:path";
import { build } from "esbuild";
import {
  createZodDedupePlugin,
  readRootPackageVersion,
  readZodBuildVersion,
  resolveBuildAliases,
  resolveBuildExternal,
} from "./build.mjs";

const cliDirectory = resolve(import.meta.dirname, "..");

await build({
  bundle: true,
  define: { __CLI_VERSION__: JSON.stringify(await readRootPackageVersion()) },
  entryPoints: [resolve(cliDirectory, "src/tw-mm-warm.ts")],
  external: resolveBuildExternal(),
  format: "cjs",
  legalComments: "none",
  logLevel: "info",
  metafile: true,
  plugins: [createZodDedupePlugin({ expectedV4Version: await readZodBuildVersion() })],
  outfile: resolve(cliDirectory, "dist/zcode-warm.cjs"),
  platform: "node",
  target: "node22",
  alias: resolveBuildAliases(),
});
