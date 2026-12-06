#!/usr/bin/env bash
# dotrush-install.sh — sourced by install-dotrush.sh and dotrush-profile.sh. Installs a DotRush
# component, the language server or the diagnostics tools, at the ref pinned in dotrush-version.json.
#
# Both components are installed the same way and, for one ref, from the same place: downloaded when
# the ref is a release tag whose GitHub release ships a bundle of every component,
# built from source at that ref otherwise. A commit, or a release missing any bundle, is built — a
# downloaded server never sits beside diagnostics built from source.

DOTRUSH_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOTRUSH_PIN_FILE="$DOTRUSH_LIB_DIR/../dotrush-version.json"
DOTRUSH_COMPONENTS="server diagnostics"

# A script that sources this file sets DOTRUSH_PROG (unexported) so its own errors carry its name.
dotrush_fail() {
  echo "${DOTRUSH_PROG:-dotrush-install}: $*" >&2
  exit 1
}

# Claude Code passes CLAUDE_PLUGIN_DATA to the language server through .lsp.json but does not set it
# for the Bash commands a skill runs. Those find the same directory from where the plugin is
# installed: <claude>/plugins/cache/<marketplace>/<plugin>/<version> keeps its data in
# <claude>/plugins/data/<plugin>-<marketplace>. Anywhere else, such as a checkout, uses the user cache.
dotrush_data_dir() {
  local root plugin marketplace
  if [[ -n "${CLAUDE_PLUGIN_DATA:-}" ]]; then
    printf '%s\n' "$CLAUDE_PLUGIN_DATA"
    return
  fi
  root="$(cd "$DOTRUSH_LIB_DIR/.." && pwd)"
  root="${root%/*}"
  plugin="${root##*/}"
  root="${root%/*}"
  marketplace="${root##*/}"
  root="${root%/*}"
  if [[ "${root##*/}" == cache && "${root%/*}" == */plugins ]]; then
    printf '%s/data/%s-%s\n' "${root%/*}" "$plugin" "$marketplace"
  else
    printf '%s\n' "${XDG_CACHE_HOME:-${HOME}/.cache}/dotrush-cc"
  fi
}

dotrush_pin_value() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$DOTRUSH_PIN_FILE" "$1" 2>/dev/null \
    || dotrush_fail "cannot read \"$1\" from $DOTRUSH_PIN_FILE"
}

# The DotRush tag or commit everything is installed from. A commit lets the plugin use DotRush work
# that is not released yet. The ref goes into URLs and install records, so it is held to the
# characters of a tag or a SHA.
dotrush_ref() {
  local ref="${DOTRUSH_REF:-}"
  if [[ -z "$ref" ]]; then
    ref="$(dotrush_pin_value ref)" || exit 1
  fi
  [[ "$ref" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || dotrush_fail "not a DotRush tag or commit SHA: '$ref'"
  printf '%s\n' "$ref"
}

dotrush_repo() {
  local repo="${DOTRUSH_REPO:-}"
  if [[ -z "$repo" ]]; then
    repo="$(dotrush_pin_value repository)" || exit 1
  fi
  [[ "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || dotrush_fail "not a GitHub owner/repository: '$repo'"
  printf '%s\n' "$repo"
}

dotrush_is_commit() {
  [[ "$1" =~ ^[0-9a-f]{40}$ ]]
}

# Where the .NET installers put the host, tried after PATH and DOTNET_ROOT: a Claude Code started from the Dock,
# the desktop app or a terminal's GUI launcher has neither. Same list as DOTNET_DIRS in lsp-proxy.py.
DOTRUSH_DOTNET_DIRS=("$HOME/.dotnet" /usr/local/share/dotnet /opt/homebrew/bin /usr/share/dotnet /usr/lib/dotnet)

dotrush_dotnet() {
  local dir
  if [[ -n "${DOTRUSH_DOTNET:-}" ]]; then
    printf '%s\n' "$DOTRUSH_DOTNET"
    return
  fi
  if command -v dotnet >/dev/null 2>&1; then
    command -v dotnet
    return
  fi
  for dir in ${DOTNET_ROOT:+"$DOTNET_ROOT"} "${DOTRUSH_DOTNET_DIRS[@]}"; do
    if [[ -f "$dir/dotnet" && -x "$dir/dotnet" ]]; then
      printf '%s\n' "$dir/dotnet"
      return
    fi
  done
  dotrush_fail "a .NET runtime is required: no dotnet on PATH, in DOTNET_ROOT or in ${DOTRUSH_DOTNET_DIRS[*]}"
}

# DotRush's build.cake `pack` step zips extension/bin/<module> into DotRush.Bundle.<module>.zip. The
# bundles are platform-neutral: the server and the tools are framework-dependent and run through dotnet.
dotrush_bundle_url() {
  local component="$1" repo="$2" ref="$3" module
  case "$component" in
    server) module="LanguageServer" ;;
    diagnostics) module="Diagnostics" ;;
    *) dotrush_fail "unknown DotRush component '$component'" ;;
  esac
  printf 'https://github.com/%s/releases/download/%s/DotRush.Bundle.%s.zip\n' "$repo" "$ref" "$module"
}

# Prints where every component at this ref comes from: "release" or "build". Only a missing bundle
# (HTTP 4xx) means build; failing to reach GitHub at all is an error, not a reason to build.
dotrush_source() {
  local repo="$1" ref="$2" component url status
  if dotrush_is_commit "$ref"; then
    echo "build"
    return
  fi
  command -v curl >/dev/null 2>&1 || dotrush_fail "curl is required to install DotRush"
  for component in $DOTRUSH_COMPONENTS; do
    url="$(dotrush_bundle_url "$component" "$repo" "$ref")" || exit 1
    curl -fsIL --retry 2 -o /dev/null "$url" 2>/dev/null && status=0 || status=$?
    case "$status" in
      0) ;;
      22) echo "build"; return ;;
      *) dotrush_fail "cannot check $url (curl exit $status)" ;;
    esac
  done
  echo "release"
}

dotrush_component_ready() {
  case "$1" in
    server) [[ -f "$2/DotRush.dll" ]] ;;
    diagnostics) [[ -f "$2/dotnet-trace.dll" && -f "$2/dotnet-gcdump.dll" ]] ;;
    *) return 1 ;;
  esac
}

dotrush_installed_ref() {
  cat "$1/.dotrush-ref" 2>/dev/null || true
}

dotrush_is_current() {
  dotrush_component_ready "$1" "$2" && [[ "$(dotrush_installed_ref "$2")" == "$3" ]]
}

# The sha256 the component's release bundle must have. DOTRUSH_SHA256_<COMPONENT> goes with a DOTRUSH_REF override;
# otherwise the pin's "sha256" entry, which describes the pin's own ref only. A release asset can be replaced after
# the tag is cut, so a bundle with no known hash is not installed at all.
dotrush_bundle_sha256() {
  local component="$1" ref="$2" var expected="" pinned
  var="DOTRUSH_SHA256_$(printf '%s' "$component" | tr '[:lower:]' '[:upper:]')"
  expected="${!var:-}"
  if [[ -z "$expected" ]]; then
    pinned="$(dotrush_pin_value ref)" || exit 1
    if [[ "$ref" == "$pinned" ]]; then
      expected="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("sha256", {}).get(sys.argv[2], ""))' \
        "$DOTRUSH_PIN_FILE" "$component" 2>/dev/null)" || dotrush_fail "cannot read \"sha256\" from $DOTRUSH_PIN_FILE"
    fi
  fi
  [[ -n "$expected" ]] \
    || dotrush_fail "no sha256 for the DotRush $component bundle of $ref: add it as \"sha256\": {\"$component\": \"<hex>\"} to $DOTRUSH_PIN_FILE, or set $var"
  [[ "$expected" =~ ^[0-9a-f]{64}$ ]] \
    || dotrush_fail "not a lowercase hex sha256 for the DotRush $component bundle: '$expected'"
  printf '%s\n' "$expected"
}

dotrush_fetch_release() {
  local component="$1" repo="$2" ref="$3" into="$4" url expected actual
  command -v unzip >/dev/null 2>&1 || dotrush_fail "unzip is required to install DotRush"
  expected="$(dotrush_bundle_sha256 "$component" "$ref")" || exit 1
  url="$(dotrush_bundle_url "$component" "$repo" "$ref")" || exit 1
  echo "dotrush-install: downloading ${url##*/} from release $ref" >&2
  curl -fsSL --retry 3 -o "$into.zip" "$url" || return 1
  actual="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$into.zip")" \
    || return 1
  [[ "$actual" == "$expected" ]] \
    || dotrush_fail "${url##*/} for $ref has sha256 $actual, not the expected $expected; nothing was installed"
  unzip -q "$into.zip" -d "$into" >&2
}

# Builds a component into $5 as DotRush's own build does. Both checkouts are shallow, and the
# submodule the component needs is fetched directly by the commit the ref pins, which took a third of
# the time `git submodule update --depth 1` did. From a0f2845 on, the server's protocol layer lives in
# the DotRush tree and .gitmodules no longer lists src/DotRush.LanguageServer.Framework: a submodule
# the ref does not list is not fetched.
dotrush_build_steps() {
  local component="$1" repo="$2" ref="$3" work="$4" out="$5"
  local source="$4/source" submodule commit url tool dotnet
  dotnet="$(dotrush_dotnet)" || return 1
  case "$component" in
    server) submodule="src/DotRush.LanguageServer.Framework" ;;
    diagnostics) submodule="src/DotRush.Debugging.Diagnostics" ;;
  esac
  git init -q "$source" || return 1
  git -C "$source" fetch -q --depth 1 "https://github.com/$repo.git" "$ref" || return 1
  git -C "$source" checkout -q FETCH_HEAD || return 1
  if url="$(git -C "$source" config -f .gitmodules "submodule.$submodule.url")"; then
    commit="$(git -C "$source" rev-parse "HEAD:$submodule")" || return 1
    git init -q "$source/$submodule" || return 1
    git -C "$source/$submodule" fetch -q --depth 1 "$url" "$commit" || return 1
    git -C "$source/$submodule" checkout -q FETCH_HEAD || return 1
  fi
  case "$component" in
    server)
      # DotRush's server task: a plain Release publish, framework-dependent and without a launcher.
      "$dotnet" publish "$source/src/DotRush.Roslyn.Server/DotRush.Roslyn.Server.csproj" -c Release \
        -o "$out" </dev/null || return 1
      ;;
    diagnostics)
      for tool in dotnet-trace dotnet-gcdump; do
        "$dotnet" publish "$source/$submodule/src/Tools/$tool/$tool.csproj" -c Release \
          -p:SatelliteResourceLanguages=en -o "$out" </dev/null || return 1
      done
      ;;
  esac
}

dotrush_install_locked() {
  local component="$1" target="$2" repo="$3" ref="$4" force="$5" origin staging log
  # Another session may have installed this ref while this one waited for the lock.
  [[ "$force" == force ]] || ! dotrush_is_current "$component" "$target" "$ref" || return 0
  origin="$(dotrush_source "$repo" "$ref")" || exit 1
  staging="$(mktemp -d "$target.new.XXXXXX")"
  if [[ "$origin" == release ]]; then
    dotrush_fetch_release "$component" "$repo" "$ref" "$staging" \
      || dotrush_fail "downloading the DotRush $component bundle for $ref failed"
  else
    command -v git >/dev/null 2>&1 || dotrush_fail "building DotRush from source needs git"
    [[ -n "$("$(dotrush_dotnet)" --list-sdks 2>/dev/null)" ]] || dotrush_fail "building DotRush from source needs a .NET SDK"
    echo "dotrush-install: DotRush $ref has no release bundles; building the $component from source (a few minutes, once per pinned ref)" >&2
    log="$(dirname "$target")/$component-build.log"
    if ! dotrush_build_steps "$component" "$repo" "$ref" "$staging.work" "$staging" > "$log" 2>&1 \
      || ! dotrush_component_ready "$component" "$staging"; then
      tail -n 20 "$log" >&2
      dotrush_fail "building the DotRush $component from $repo@$ref failed; full log: $log"
    fi
    rm -f "$log"
  fi
  dotrush_component_ready "$component" "$staging" || dotrush_fail "the DotRush $component for $ref is missing its files"
  printf '%s\n' "$ref" > "$staging/.dotrush-ref"
  printf '%s\n' "$origin" > "$staging/.dotrush-source"
  rm -rf "$target"
  [[ ! -e "$target" ]] || dotrush_fail "could not remove the previous DotRush $component at $target (is it still running?)"
  mv "$staging" "$target"
  # 0.4.0 installed NuGet diagnostics tools beside the data directory's diagnostics.
  [[ "$component" != diagnostics ]] || rm -rf "$(dirname "$target")/diagnostics-tools"
  echo "dotrush-install: DotRush $component $ref ($origin) installed in $target" >&2
}

# Takes the lock directory $1 that sessions sharing the data dir contend for, and records this process's PID in it.
# A lock whose holder has exited is taken over, and so is one that still has no PID a few seconds on: the PID is
# written right after the lock is made, so that lock was left by a process killed in between, and nothing else would
# ever reclaim it. Waits at most $2 seconds, printing $5 once when it starts waiting. Failures go through the
# function named $3, which must exit; $4 names the lock in them (e.g. "build lock").
dotrush_lock() {
  local lock="$1" timeout="$2" fail="$3" what="$4" waiting="$5" holder waited=0 pidless=0
  until mkdir "$lock" 2>/dev/null; do
    holder="$(cat "$lock/pid" 2>/dev/null || true)"
    if [[ -z "$holder" ]]; then
      pidless=$((pidless + 1))
      if (( pidless > 3 )); then
        rm -rf "$lock" 2>/dev/null || "$fail" "cannot remove the abandoned $what $lock; remove it by hand"
        pidless=0
        continue
      fi
    elif ! kill -0 "$holder" 2>/dev/null; then
      rm -rf "$lock" 2>/dev/null || "$fail" "cannot remove the $what $lock left by process $holder; remove it by hand"
      continue
    else
      pidless=0
    fi
    (( waited < timeout )) || "$fail" "timed out waiting for another session to release $lock"
    (( waited > 0 )) || echo "$waiting" >&2
    waited=$((waited + 1))
    sleep 1
  done
  echo "$$" > "$lock/pid"
}

# Installs a component at the pinned ref into $2 unless it is already there; "force" as $3 reinstalls.
# Sessions share the directory, so the install holds $2.lock (see dotrush_lock): a lock left by a killed
# process is taken over. The result is prepared beside $2 and swapped in whole, so nothing of a
# previous ref survives, and a failed install leaves the previous one in place.
dotrush_install() {
  local component="$1" target="$2" force="${3:-}" repo ref lock status
  repo="$(dotrush_repo)" || exit 1
  ref="$(dotrush_ref)" || exit 1
  [[ "$force" == force ]] || ! dotrush_is_current "$component" "$target" "$ref" || return 0
  lock="$target.lock"
  mkdir -p "$(dirname "$target")"
  # An install downloads and builds the server, so it may hold the lock for up to half an hour.
  dotrush_lock "$lock" 1800 dotrush_fail "install lock" \
    "dotrush-install: waiting for another session installing the DotRush $component"
  # dotrush_fail exits from inside the install, and the trap cleans up on that path too.
  trap "rm -rf $(printf '%q' "$lock") $(printf '%q' "$target").new.*" EXIT
  dotrush_install_locked "$component" "$target" "$repo" "$ref" "$force" && status=0 || status=$?
  trap - EXIT
  rm -rf "$lock" "$target".new.*
  return "$status"
}
