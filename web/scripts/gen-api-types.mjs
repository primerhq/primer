// Generate src/api/schema.d.ts from the server's OpenAPI schema.
// PRIMER_OPENAPI_URL (default http://127.0.0.1:9000/v1/openapi.json) first;
// if that is unreachable, build the schema in-process with uv run.
import { spawnSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outPath = path.join(webRoot, "src", "api", "schema.d.ts");
const url =
  process.env.PRIMER_OPENAPI_URL || "http://127.0.0.1:9000/v1/openapi.json";

async function loadSchema() {
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (e) {
    const reason = e instanceof Error ? e.message : String(e);
    console.warn(`gen:api: ${url} unavailable (${reason}); falling back to uv run`);
    const repoRoot = path.resolve(webRoot, "..");
    const r = spawnSync(
      "uv",
      [
        "run",
        "python",
        "-c",
        "import json; from primer.api.app import create_app; print(json.dumps(create_app().openapi()))",
      ],
      { cwd: repoRoot, encoding: "utf8", maxBuffer: 128 * 1024 * 1024 },
    );
    if (r.status !== 0) {
      throw new Error(`gen:api: uv run failed:\n${r.stderr || r.error?.message}`);
    }
    return JSON.parse(r.stdout);
  }
}

const schema = await loadSchema();
const { default: openapiTS, astToString } = await import("openapi-typescript");
const result = await openapiTS(schema);
const code = typeof result === "string" ? result : astToString(result);
// Repo hard rule: never commit U+2014. The server docstrings carry them;
// swap them for ASCII "--" in the generated type declarations.
writeFileSync(outPath, `${code.trimEnd().replaceAll("\u2014", "--")}\n`);
console.log(`gen:api: wrote ${path.relative(process.cwd(), outPath)}`);