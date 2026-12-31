#!/usr/bin/env bash
# Build one platform-independent engine, then package the three supported targets.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ "${GITHUB_ACTIONS:-}" == true && "$ROOT" == "${GITHUB_WORKSPACE:-}" && -n "${RUNNER_TEMP:-}" ]] || {
  echo "This build driver requires an isolated GitHub Actions checkout" >&2; exit 1;
}
cd "$ROOT"
export XIAOBEI_NODE_VERSION=24.22.3
stage="$RUNNER_TEMP/engine"

build_stage() {
  source openclaw.version
  git clone https://github.com/openclaw/openclaw.git openclaw
  git -C openclaw checkout "$OPENCLAW_COMMIT"
  bash scripts/apply-addons.sh --no-build --no-restart --skip-crew
  (cd openclaw && NODE_OPTIONS=--max-old-space-size=8192 pnpm build && NODE_OPTIONS=--max-old-space-size=8192 pnpm ui:build)
  node scripts/openclaw-plugins.mjs verify
  test -f browser/dist/client/index.js
  test -f browser/dist/broker/server.js
set -euo pipefail
REPO="$GITHUB_WORKSPACE"
STAGE="$RUNNER_TEMP/engine"
rm -rf "$STAGE"
mkdir -p "$STAGE/bin" "$STAGE/tools"
git -C "$REPO" rev-parse HEAD > "$STAGE/xiaobei.commit"

# 1. openclaw 引擎：dist + 源码 + lockfile + package.jsons，排除 node_modules / .git / 缓存
#    用户侧 pnpm install --prod 按 lockfile 重建 node_modules
#    Plugin SDK 的生成包装包属于构建产物，必须保留。
node "$REPO/scripts/openclaw-plugins.mjs" rsync-excludes > "$RUNNER_TEMP/openclaw-plugin-excludes"
rsync -a \
  --exclude-from="$RUNNER_TEMP/openclaw-plugin-excludes" \
  --include='/dist/extensions/node_modules/' \
  --include='/dist/extensions/node_modules/openclaw/***' \
  --exclude='node_modules' \
  --exclude='.git' \
  --exclude='*.tsbuildinfo' \
  --exclude='coverage' \
  --exclude='apps' \
  "$REPO/openclaw/" "$STAGE/openclaw/"

# 2. pnpm 的 launcher + 目标平台原生包在各平台打包时加入。
#    保留用户安装入口 tools/pnpm/bin/pnpm.mjs，不在用户机临时下载 pnpm。

# 3. xiaobei-browser（dist + bridge + fixed assets, dependencies installed on target）
rsync -a --exclude='node_modules' --exclude='.git' --exclude='.browsers' \
  "$REPO/browser/" "$STAGE/browser/"
# 随包保存固定 GeoIP 和 uBlock，客户安装不依赖历史 tag 或 Mozilla 下载。
node "$REPO/scripts/prepare-browser-data.mjs" --output "$STAGE/browser/data"

# 4. xiaobei 模板与脚本
# npm 包和 Playwright 浏览器在目标机器安装，不能从 CI 缓存带入 tarball。
rsync -a --exclude='node_modules' --exclude='package-lock.json' --exclude='.browsers' \
  --exclude='.deck-render-browser' "$REPO/crews/" "$STAGE/crews/"
rsync -a --exclude='node_modules' "$REPO/skills/" "$STAGE/skills/"
cp -a "$REPO/config-templates" "$STAGE/config-templates"
cp -a "$REPO/scripts" "$STAGE/scripts"
# awada 本地插件（TS，jiti 加载；ship 源码 + lockfile，排除 node_modules，
# 用户侧 install.sh 在 awada/ 下 npm install --omit=dev 装 silk-wasm+typebox+ws+zod）
rsync -a --exclude='node_modules' --exclude='.git' \
  "$REPO/awada/" "$STAGE/awada/"
cp "$REPO/openclaw.version" "$REPO/version" "$STAGE/"
# 仓根 requirements.txt（install.sh install_python_deps 扫 skills/crews/仓根，
# 不打进则用户侧 Step 4 报 "No requirements.txt found"）
[ -f "$REPO/requirements.txt" ] && cp "$REPO/requirements.txt" "$STAGE/" || true
# openclaw-weixin 插件 pin（install.sh 据此装插件，国内 npmmirror）
[ -f "$REPO/openclaw-weixin.version.json" ] && cp "$REPO/openclaw-weixin.version.json" "$STAGE/" || true

# Remove build-only workspace entries before shipping the runtime.
node "$STAGE/scripts/openclaw-plugins.mjs" trim-distribution "$STAGE/openclaw"

# 5. 体积 breakdown（诊断）
(
  set +e +o pipefail
  echo "📊 engine top-level:"
  du -sh "$STAGE"/* 2>/dev/null | sort -rh
  echo "📊 openclaw top-level:"
  du -sh "$STAGE/openclaw"/* 2>/dev/null | sort -rh | head -15
) || true



}

verify_node() {
  local actual expected
  actual="$(sha256sum "$1" | cut -d' ' -f1)"
  expected="$(awk -v name="$2" '$2 == name {print $1}' "$RUNNER_TEMP/node-SHASUMS256.txt")"
  [[ -n "$expected" && "$actual" == "$expected" ]] || { echo "Portable Node checksum mismatch" >&2; exit 1; }
}

pack_targets() {
  STAGE="$stage"
  [[ -d "$STAGE/openclaw/dist" ]] || { echo "Compiled engine missing" >&2; exit 1; }
  cp "$ROOT/version" "$STAGE/version"
  git rev-parse HEAD > "$STAGE/xiaobei.commit"
  ASSET_TAG="$(tr -d '[:space:]' < version)"
  [[ "$ASSET_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid version" >&2; exit 1; }
  mkdir -p "$RUNNER_TEMP/out" "$RUNNER_TEMP/node-extract"
  node scripts/prepare-portable-pnpm.mjs --output "$RUNNER_TEMP/portable-pnpm"
  curl --retry 3 -fsSL "https://nodejs.org/dist/v${XIAOBEI_NODE_VERSION}/SHASUMS256.txt" -o "$RUNNER_TEMP/node-SHASUMS256.txt"
declare -A NODE_TARGETS=(
  [linux-x64]=linux-x64
  [mac-arm64]=darwin-arm64
  [win-x64]=win-x64
)

for plat in linux-x64 win-x64 mac-arm64; do
  subdir="node-v${XIAOBEI_NODE_VERSION}-${NODE_TARGETS[$plat]}"
  url="https://nodejs.org/dist/v${XIAOBEI_NODE_VERSION}/$subdir"
  echo "=== packaging $plat ==="
  PKG="$RUNNER_TEMP/pkg-$plat"
  rm -rf "$PKG"
  cp -a "$STAGE" "$PKG"
  cp -a "$RUNNER_TEMP/portable-pnpm/$plat" "$PKG/tools/pnpm"
  # asset 名用 git tag（release 的 source of truth），与 install.sh 按 tag 拉对齐
  TAG="$ASSET_TAG"

  # Ship the target archive; create the venv at the customer's final path.
  node "$GITHUB_WORKSPACE/scripts/python-runtime.mjs" bundle --root "$GITHUB_WORKSPACE" --platform "$plat" --output "$PKG/tools/python-assets"

  # portable Node
  if [[ "$plat" == win-x64 ]]; then
    curl --retry 3 -fsSL -o "$RUNNER_TEMP/node.zip" "$url.zip"
    verify_node "$RUNNER_TEMP/node.zip" "$subdir.zip"
    unzip -q "$RUNNER_TEMP/node.zip" -d "$RUNNER_TEMP/node-extract"
    mv "$RUNNER_TEMP/node-extract/$subdir" "$PKG/tools/node"
  else
    curl --retry 3 -fsSL -o "$RUNNER_TEMP/node.tar.xz" "$url.tar.xz"
    verify_node "$RUNNER_TEMP/node.tar.xz" "$subdir.tar.xz"
    tar -xJf "$RUNNER_TEMP/node.tar.xz" -C "$RUNNER_TEMP/node-extract"
    mv "$RUNNER_TEMP/node-extract/$subdir" "$PKG/tools/node"
  fi

  if [[ "$plat" == linux-x64 ]]; then
    COREPACK_ENABLE_NETWORK=0 "$PKG/tools/node/bin/node" "$PKG/tools/pnpm/bin/pnpm.mjs" --version
  fi

  # wrapper: <ROOT>/bin/openclaw → portable node + openclaw.mjs（ROOT 默认 ~/.xiaobei）
  cat > "$PKG/bin/openclaw" <<'EOF'
#!/usr/bin/env bash
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$HERE/scripts/lib/python-runtime.sh"
xiaobei_use_python_runtime "$HERE" || exit $?
exec "$HERE/tools/node/bin/node" "$HERE/openclaw/openclaw.mjs" "$@"
EOF
  chmod +x "$PKG/bin/openclaw"
  # Windows 原生 .cmd wrapper（WSL/Git Bash 用户可用上面 bash 版）
  if [[ "$plat" == win-x64 ]]; then
    cat > "$PKG/bin/openclaw.cmd" <<'EOF'
@echo off
setlocal
set "HERE=%~dp0.."
set "PATH=%HERE%\tools\python\Scripts;%PATH%"
set "VIRTUAL_ENV=%HERE%\tools\python"
set "PYTHONNOUSERSITE=1"
"%HERE%\tools\node\node.exe" "%HERE%\openclaw\openclaw.mjs" %*
EOF
  fi

  # mac/win 用 .tar.gz（bsdtar 原生支持 gzip，小白机无 zstd 二进制）；linux 用 .tar.zst（压缩率更好）
  # win-x64 额外加 --dereference：Windows bsdtar 无法创建 symlink（哪怕 Administrator，
  # 相对 symlink + \\?\ 前缀 → "Invalid argument"），打包时把 symlink 解引用成真实文件副本。
  # 树内 703 个 symlink 全是相对、目标在树内、全是文件（无目录链接），解引用安全无功能损失
  # （CLAUDE.md→AGENTS.md、rubric_notes.md→../rubric_notes.md、dist-runtime .d.ts→dist/... 都是部署态只读引用）。
  if [[ "$plat" == linux-x64 ]]; then
    ASSET="xiaobei-${TAG}-${plat}.tar.zst"
    tar --zstd -cf "$RUNNER_TEMP/out/$ASSET" -C "$PKG" .
  elif [[ "$plat" == win-x64 ]]; then
    ASSET="xiaobei-${TAG}-${plat}.tar.gz"
    tar --dereference -czf "$RUNNER_TEMP/out/$ASSET" -C "$PKG" .
  else
    ASSET="xiaobei-${TAG}-${plat}.tar.gz"
    tar -czf "$RUNNER_TEMP/out/$ASSET" -C "$PKG" .
  fi
  ls -lh "$RUNNER_TEMP/out/$ASSET"
done

# 给后续步骤用


ls -lh "$RUNNER_TEMP/out/"
node --input-type=module <<'JS'
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
const root = 'crews/main/skills/platform-runtime';
const profile = JSON.parse(fs.readFileSync(`${root}/runtime-profile.json`, 'utf8'));
const filename = profile.artifact.filename;
assert.equal(path.basename(filename), filename);
// An unchanged runtime can retain its download URL across product releases.
const artifactUrl = new URL(profile.artifact.url);
assert.equal(artifactUrl.origin, 'https://github.com');
const artifactPath = artifactUrl.pathname.split('/');
assert.deepEqual(artifactPath.slice(0, 5), ['', 'TeamWiseFlow', 'xiaobei', 'releases', 'download']);
assert.equal(artifactPath.length, 7);
assert.match(artifactPath[5], /^v\d+\.\d+\.\d+$/);
assert.equal(artifactPath[6], filename);
const archive = fs.readFileSync(`${root}/assets/${filename}`);
assert.equal(profile.integrity, 'sha512-' + createHash('sha512').update(archive).digest('base64'));
const checksum = createHash('sha256').update(archive).digest('hex') + '  ' + filename + '\n';
assert.equal(fs.readFileSync(`${root}/assets/${filename}.sha256`, 'utf8'), checksum);
const output = path.join(process.env.RUNNER_TEMP, 'out');
fs.copyFileSync(`${root}/assets/${filename}`, path.join(output, filename));
fs.writeFileSync(path.join(output, `${filename}.sha256`), checksum);
JS

  node scripts/distribution-inputs.mjs packages --directory "$RUNNER_TEMP/out"
}

case "${1:-}" in
  build-stage) build_stage ;;
  pack) pack_targets ;;
  *) echo "Usage: build-distribution.sh build-stage|pack" >&2; exit 2 ;;
esac
