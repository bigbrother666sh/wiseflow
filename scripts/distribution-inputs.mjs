#!/usr/bin/env node
// Identity and provenance for the shared CI/release engine. No external packages.
import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

export const NODE_VERSION = "24.22.3";
export const PLATFORMS = ["linux-x64", "win-x64", "mac-arm64"];
export const ENGINE_ARTIFACT = "xiaobei-engine";
const TAG = /^v\d+\.\d+\.\d+$/;
const git = (root, ...args) => execFileSync("git", args, { cwd: root, encoding: "utf8" }).trim();

export function inputKey(root, ref = "HEAD") {
  const hash = createHash("sha256").update(JSON.stringify({ schema: 1, node: NODE_VERSION, platforms: PLATFORMS }));
  const entries = execFileSync("git", ["ls-tree", "-rz", ref], { cwd: root }).toString("utf8").split("\0");
  // Auto Release changes only this metadata file. All code, modes, locks,
  // workflow definitions and build scripts remain part of the identity.
  for (const entry of entries) {
    if (!entry) continue;
    if (entry.slice(entry.indexOf("\t") + 1) === "version") {
      const mode = entry.split(" ")[0];
      if (!["100644", "100755"].includes(mode)) throw new Error("version must be a regular tracked file");
      hash.update(`version-mode:${mode}\0`);
    } else hash.update(entry + "\0");
  }
  return hash.digest("hex");
}

export async function sha256(file) {
  const hash = createHash("sha256");
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return hash.digest("hex");
}

function output(values) {
  for (const [key, value] of Object.entries(values)) {
    if (/\r|\n/.test(String(value))) throw new Error("Invalid workflow output");
    const line = `${key}=${value}\n`;
    if (process.env.GITHUB_OUTPUT) fs.appendFileSync(process.env.GITHUB_OUTPUT, line);
    else process.stdout.write(line);
  }
}

export async function github(resource) {
  const token = process.env.GH_TOKEN || process.env.GITHUB_TOKEN;
  if (!token) throw new Error("GitHub token is required for release provenance checks");
  const response = await fetch(`https://api.github.com/repos/${resource}`, {
    headers: { Authorization: `Bearer ${token}`, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28" },
    signal: AbortSignal.timeout(30_000),
  });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`GitHub metadata request failed: HTTP ${response.status}`);
  return response.json();
}

export async function findValidatedRun(root, repo, prNumber, api = github) {
  const none = { run_id: "", artifact_id: "" };
  if (!/^\d+$/.test(prNumber) || prNumber === "0") return none;
  const pr = await api(`${repo}/pulls/${prNumber}`);
  if (!pr?.merged || pr.base?.repo?.full_name !== repo || pr.base.ref !== "master" || !pr.head?.repo?.full_name) return none;
  try { git(root, "merge-base", "--is-ancestor", pr.merge_commit_sha, "HEAD"); }
  catch { return none; }
  if (inputKey(root, pr.merge_commit_sha) !== inputKey(root)) return none;
  const runs = await api(`${repo}/actions/runs?head_sha=${pr.head.sha}&event=pull_request&per_page=100`);
  for (const run of runs?.workflow_runs ?? []) {
    if (run.repository?.full_name !== repo || run.path !== ".github/workflows/ci.yml" ||
        run.event !== "pull_request" || run.head_sha !== pr.head.sha ||
        run.head_repository?.full_name !== pr.head.repo?.full_name ||
        (run.pull_requests?.length && !run.pull_requests.some(p => p.number === Number(prNumber)))) continue;
    if (run.status !== "completed") return { ...none, pending_run_id: String(run.id) };
    if (run.conclusion !== "success") return { ...none, failed_run_id: String(run.id) };
    const jobs = await api(`${repo}/actions/runs/${run.id}/jobs?filter=all&per_page=100`);
    if (!PLATFORMS.every(platform => jobs?.jobs?.filter(job => job.name.endsWith(`native (${platform})`))
      .sort((a, b) => b.id - a.id)[0]?.conclusion === "success")) continue;
    const artifacts = await api(`${repo}/actions/runs/${run.id}/artifacts?per_page=100`);
    const artifact = artifacts?.artifacts?.find(a => a.name === ENGINE_ARTIFACT && !a.expired);
    if (artifact?.id) return { run_id: String(run.id), artifact_id: String(artifact.id) };
  }
  return none;
}

export async function waitForValidatedRun(root, repo, prNumber, {
  api = github, waitMs = 90 * 60_000, pollMs = 30_000,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)), now = Date.now,
} = {}) {
  const deadline = now() + waitMs;
  while (true) {
    const result = await findValidatedRun(root, repo, prNumber, api);
    if (result.failed_run_id) throw new Error(`Matching PR CI ${result.failed_run_id} did not pass; resolve it before publishing`);
    if (!result.pending_run_id) return result;
    if (now() >= deadline) throw new Error(`Matching PR CI ${result.pending_run_id} is still running; no duplicate build was started`);
    console.error(`Waiting for matching PR CI ${result.pending_run_id}; not starting a second build`);
    await sleep(Math.min(pollMs, deadline - now()));
  }
}

export async function verifyEngine(root, directory) {
  const manifest = JSON.parse(fs.readFileSync(path.join(directory, "engine.json"), "utf8"));
  if (manifest.schema !== 1 || manifest.nodeVersion !== NODE_VERSION ||
      JSON.stringify(manifest.platforms) !== JSON.stringify(PLATFORMS)) throw new Error("Unsupported engine artifact manifest");
  if (manifest.inputsKey !== inputKey(root)) return false;
  if (!/^[a-f0-9]{40}$/.test(manifest.sourceSha) ||
      manifest.archiveSha256 !== await sha256(path.join(directory, "engine.tar.gz"))) throw new Error("Engine artifact checksum or source identity mismatch");
  return true;
}

export function packageNames(version, runtimeFile) {
  if (path.basename(runtimeFile) !== runtimeFile) throw new Error("Invalid runtime asset name");
  return [...PLATFORMS.map(p => `xiaobei-${version}-${p}.tar.${p === "linux-x64" ? "zst" : "gz"}`),
    runtimeFile, `${runtimeFile}.sha256`, "distribution.json", "SHA256SUMS"];
}

export async function verifyPackages(root, directory) {
  const manifest = JSON.parse(fs.readFileSync(path.join(directory, "distribution.json")));
  const version = fs.readFileSync(path.join(root, "version"), "utf8").trim();
  const profile = JSON.parse(fs.readFileSync(path.join(root, "crews/main/skills/platform-runtime/runtime-profile.json")));
  const names = packageNames(version, profile.artifact.filename);
  if (manifest.schema !== 1 || manifest.version !== version || manifest.sourceSha !== git(root, "rev-parse", "HEAD") ||
      manifest.inputsKey !== inputKey(root) || manifest.nodeVersion !== NODE_VERSION ||
      JSON.stringify(manifest.platforms) !== JSON.stringify(PLATFORMS) ||
      JSON.stringify(fs.readdirSync(directory).sort()) !== JSON.stringify([...names].sort()))
    throw new Error("Distribution files or source identity changed before publication");
  const files = names.filter(n => !["distribution.json", "SHA256SUMS"].includes(n));
  if (JSON.stringify(Object.keys(manifest.files).sort()) !== JSON.stringify([...files].sort()))
    throw new Error("Unexpected distribution manifest files");
  const hashes = {};
  for (const name of files) {
    hashes[name] = await sha256(path.join(directory, name));
    if (manifest.files[name] !== hashes[name]) throw new Error(`Distribution checksum mismatch: ${name}`);
  }
  hashes["distribution.json"] = await sha256(path.join(directory, "distribution.json"));
  if (fs.readFileSync(path.join(directory, "SHA256SUMS"), "utf8") !==
      Object.entries(hashes).map(([name, hash]) => `${hash}  ${name}\n`).join("")) throw new Error("Distribution checksum index mismatch");
}

export async function releaseGate(root, opts, api = github) {
  const version = fs.readFileSync(path.join(root, "version"), "utf8").trim();
  if (!TAG.test(opts.tag) || version !== opts.tag) throw new Error("Release tag must match the selected source version");
  if (opts.maintenance !== "true" && git(root, "rev-parse", `refs/tags/${opts.tag}^{commit}`) !== git(root, "rev-parse", "HEAD"))
    throw new Error("Release source must be the exact tagged commit");
  const release = await api(`${opts.repo}/releases/tags/${opts.tag}`);
  if (release && !release.draft && opts.replace !== "true") {
    const profile = JSON.parse(fs.readFileSync(path.join(root, "crews/main/skills/platform-runtime/runtime-profile.json")));
    if (!packageNames(version, profile.artifact.filename).every(name => release.assets.some(asset => asset.name === name)))
      throw new Error("Published release is incomplete or uses an older format; explicit replace_release is required to rebuild it");
    return true;
  }
  return false;
}

async function main() {
  const [action, ...args] = process.argv.slice(2), opts = {};
  for (let i = 0; i < args.length; i += 2) {
    if (!/^--[a-z-]+$/.test(args[i]) || args[i + 1] === undefined) throw new Error("Options must be --name value pairs");
    opts[args[i].slice(2)] = args[i + 1];
  }
  const root = path.resolve(opts.root || ".");
  if (action === "identity") return output({ key: inputKey(root), version: fs.readFileSync(path.join(root, "version"), "utf8").trim(), node: NODE_VERSION });
  if (action === "find") {
    if (!/^[\w.-]+\/[\w.-]+$/.test(opts.repo)) throw new Error("Invalid repository");
    return output(await waitForValidatedRun(root, opts.repo, opts.pr || "0"));
  }
  if (action === "verify-engine") return output({ restored: await verifyEngine(root, opts.directory) });
  if (action === "verify-packages") return verifyPackages(root, opts.directory);
  if (action === "write-engine") {
    const value = { schema: 1, inputsKey: inputKey(root), sourceSha: git(root, "rev-parse", "HEAD"),
      nodeVersion: NODE_VERSION, platforms: PLATFORMS, archiveSha256: await sha256(opts.archive) };
    fs.writeFileSync(opts.output, JSON.stringify(value, null, 2) + "\n");
    return;
  }
  if (action === "gate") {
    return output({ skip: await releaseGate(root, opts) });
  }
  if (action === "packages") {
    const directory = path.resolve(opts.directory), version = fs.readFileSync(path.join(root, "version"), "utf8").trim();
    const profile = JSON.parse(fs.readFileSync(path.join(root, "crews/main/skills/platform-runtime/runtime-profile.json")));
    const names = packageNames(version, profile.artifact.filename).filter(n => !["distribution.json", "SHA256SUMS"].includes(n));
    const hashes = {};
    for (const name of names) hashes[name] = await sha256(path.join(directory, name));
    fs.writeFileSync(path.join(directory, "distribution.json"), JSON.stringify({ schema: 1, version,
      sourceSha: git(root, "rev-parse", "HEAD"), inputsKey: inputKey(root), nodeVersion: NODE_VERSION, platforms: PLATFORMS, files: hashes }, null, 2) + "\n");
    hashes["distribution.json"] = await sha256(path.join(directory, "distribution.json"));
    fs.writeFileSync(path.join(directory, "SHA256SUMS"), Object.entries(hashes).map(([name, hash]) => `${hash}  ${name}\n`).join(""));
    return;
  }
  throw new Error(`Unknown distribution metadata action: ${action}`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
