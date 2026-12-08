// Build the extension: validate the manifest and scripts, then zip the files Chrome
// needs. No dependencies -- Node 18+ (uses the built-in fetch-free APIs only).
//
//   node build.mjs          -> dist/tokvault-extension.zip
//   node build.mjs --check  -> validate only

import { readFileSync, mkdirSync, existsSync, rmSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const root = dirname(fileURLToPath(import.meta.url));
const FILES = ["manifest.json", "background.js", "popup.html", "popup.css", "popup.js", "options.html", "options.js"];

function fail(message) {
  console.error("ERROR: " + message);
  process.exit(1);
}

// 1. Every referenced file exists.
const manifest = JSON.parse(readFileSync(join(root, "manifest.json"), "utf8"));
for (const file of FILES) {
  if (!existsSync(join(root, file))) fail("missing file: " + file);
  if (statSync(join(root, file)).size === 0) fail("empty file: " + file);
}

// 2. The manifest points at files that exist.
const referenced = [manifest.action.default_popup, manifest.background.service_worker, manifest.options_page];
for (const ref of referenced) {
  if (!FILES.includes(ref)) fail("manifest references an unlisted file: " + ref);
}
if (manifest.manifest_version !== 3) fail("expected Manifest V3");

// 3. Scripts parse.
for (const script of ["background.js", "popup.js", "options.js"]) {
  const result = spawnSync(process.execPath, ["--check", join(root, script)], { encoding: "utf8" });
  if (result.status !== 0) fail(script + " does not parse:\n" + result.stderr);
}

console.log("manifest and scripts are valid (" + FILES.length + " files)");
if (process.argv.includes("--check")) process.exit(0);

// 4. Zip with whichever archiver the system provides.
const dist = join(root, "dist");
mkdirSync(dist, { recursive: true });
const zipPath = join(dist, "tokvault-extension.zip");
if (existsSync(zipPath)) rmSync(zipPath);

const candidates = [
  ["zip", ["-r", "-q", zipPath, ...FILES]],
  ["tar", ["-a", "-c", "-f", zipPath, ...FILES]],
  ["powershell", ["-NoProfile", "-Command", `Compress-Archive -Path ${FILES.map((f) => `'${join(root, f)}'`).join(",")} -DestinationPath '${zipPath}' -Force`]],
];
let built = false;
for (const [command, args] of candidates) {
  const result = spawnSync(command, args, { cwd: root, encoding: "utf8" });
  if (result.status === 0 && existsSync(zipPath)) {
    console.log("built " + zipPath + " (" + statSync(zipPath).size + " bytes)");
    built = true;
    break;
  }
}
if (!built) {
  console.log("No zip utility found (zip, tar or PowerShell). The extension is ready to load unpacked from this directory.");
}
