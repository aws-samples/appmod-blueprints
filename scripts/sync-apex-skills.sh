#!/usr/bin/env bash
#
# sync-apex-skills.sh — Vendor a pinned subset of APEX EKS skills into PEEKS.
#
# WHAT: Clones the APEX skills repo (aws-samples/sample-apex-skills) at a PINNED
#       tag and copies a fixed set of EKS skills into .kiro/skills/ so they
#       ship by default in every participant's Kiro `peeks` agent — no manual
#       step, no network dependency at workshop boot.
#
# WHO:  Maintainer script. Run it manually (in a dev/CI checkout), review the
#       resulting diff, and commit. It is NOT run on participant IDEs.
#
# REFRESH: bump APEX_REF below to a newer stable tag, re-run, review, commit.
#
# GUARANTEES:
#   - Pinned tag + recorded commit SHA (never a floating branch like `main`).
#   - Idempotent: re-running with the same APEX_REF produces identical output.
#   - Only the fixed names in APEX_SKILLS are ever removed or written, so the
#     PEEKS-owned skills (troubleshoot-kro, troubleshoot-platform, manage-addons)
#     and the flat add-ack-controller-multi-account.md are untouched. The
#     collision guard below is a STATIC assertion over the two arrays: it cannot
#     fire at runtime, it exists to stop a future edit introducing an overlap.
#   - Fails cleanly with a clear message if the network or tag is unavailable,
#     leaving the vendored skills untouched: every requested skill is verified
#     present upstream, and all of them are staged, BEFORE anything in place is
#     replaced. The swap itself uses renames only, never a recursive delete, so
#     no failure can leave a half-removed skill directory behind.
#   - One refresh at a time per checkout (a mkdir lock beside .kiro/skills),
#     and a displaced original is moved back if its replacement rename fails.
#   - No hardcoded account IDs, regions, or other environment-specific values.
#
# NOT guaranteed: removing a skill from APEX_SKILLS does not prune its already
# vendored directory. Delete it by hand in the same commit, or APEX_VERSION's
# `skills=` line will stop listing a directory that is still on disk.

set -euo pipefail

# ---------------------------------------------------------------------------
# Pinned APEX release — DO NOT use a floating branch (security/reproducibility).
# ---------------------------------------------------------------------------
APEX_REPO="https://github.com/aws-samples/sample-apex-skills"
APEX_REF="v1.3.0"   # pinned tag; bump to refresh

# EKS skills to vendor (subset of the APEX skills/ directory).
APEX_SKILLS=(
  eks-recon
  eks-platform-engineering
  eks-best-practices
  eks-security
  eks-upgrade-check
  eks-cost-intelligence
)

# PEEKS-owned skills that must never be overwritten by this script.
PEEKS_SKILLS=(
  troubleshoot-kro
  troubleshoot-platform
  manage-addons
)

# ---------------------------------------------------------------------------
# Resolve paths relative to the repo (this script lives in scripts/).
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SKILLS_DIR="$REPO_ROOT/.kiro/skills"

log() { printf '\033[0;36m▸ %s\033[0m\n' "$*"; }
ok()  { printf '\033[0;32m✓ %s\033[0m\n' "$*"; }
err() { printf '\033[0;31m✗ %s\033[0m\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Preconditions.
# ---------------------------------------------------------------------------
command -v git >/dev/null 2>&1 || { err "git is required but not found in PATH"; exit 1; }
# ps backs the staging sweep's liveness check. If it were missing or unusable,
# `! ps -p <pid>` would succeed for a LIVE process and the sweep would delete a
# concurrent invocation's staging directory, so fail loudly rather than degrade.
command -v ps >/dev/null 2>&1 || { err "ps is required but not found in PATH"; exit 1; }
ps -p $$ >/dev/null 2>&1 || { err "ps -p does not work here; refusing to run, as the staging sweep depends on it"; exit 1; }
[ -d "$SKILLS_DIR" ] || { err "skills dir not found: $SKILLS_DIR — run this from the PEEKS repo"; exit 1; }

# Collision guard: an APEX skill must never share a name with a PEEKS skill.
for a in "${APEX_SKILLS[@]}"; do
  for p in "${PEEKS_SKILLS[@]}"; do
    if [ "$a" = "$p" ]; then
      err "name collision: APEX skill '$a' would overwrite PEEKS skill '$p' — aborting"
      exit 1
    fi
  done
done

# ---------------------------------------------------------------------------
# Clone the pinned tag into a temp dir (cleaned up on exit).
# ---------------------------------------------------------------------------
TMP="$(mktemp -d)"

# Cleanup must never change the exit status: it also runs after a SUCCESSFUL
# vendor, and the staging dir then holds the displaced originals, which can
# contain a child this user cannot delete (read-only subdirectory, immutable
# file). A bare `rm -rf` there would fail and turn a completed vendor into a
# non-zero exit. So every removal is tolerant, a leftover is reported loudly
# with the exact path, and the original status is restored on the way out.
# STAGE and LOCK are assigned later; ${VAR:-} keeps this safe under `set -u` if
# the script aborts before that point.
#
# Before the staging dir goes, any displaced original whose live path is now
# empty is moved back. That is the case where the swap loop displaced a skill
# and the rename of its replacement then failed: deleting STAGE there would
# delete the only remaining copy. If a restore itself fails, STAGE is kept so
# the original is still on disk, and the run exits non-zero.
cleanup() {
  local rc=$?
  local orig name restore_failed=0
  rm -rf "$TMP" 2>/dev/null || true
  if [ -n "${STAGE:-}" ] && [ -e "${STAGE:-}" ]; then
    for orig in "$STAGE"/.replaced-*; do
      # The glob is literal when nothing matches, hence the -e test.
      [ -e "$orig" ] || continue
      name="${orig##*/.replaced-}"
      if [ ! -e "$SKILLS_DIR/$name" ] && [ ! -L "$SKILLS_DIR/$name" ]; then
        if mv "$orig" "$SKILLS_DIR/$name" 2>/dev/null; then
          err "swap of $name failed; restored the original" || true
        else
          restore_failed=1
          err "swap of $name failed and the original could not be restored; it is at $orig" || true
        fi
      fi
    done
    if [ "$restore_failed" -eq 1 ]; then
      err "staging dir kept so no original is lost: $STAGE" || true
      [ "$rc" -ne 0 ] || rc=1
    else
      rm -rf "$STAGE" 2>/dev/null || true
      # `|| true` because err writes to stderr: a closed or full stderr must not
      # be what turns a completed vendor into a non-zero exit.
      if [ -e "$STAGE" ]; then
        err "staging dir left behind: $STAGE — remove it by hand" || true
      fi
    fi
  fi
  # Release the refresh lock last, and only if this run took it.
  if [ "${LOCK_HELD:-0}" -eq 1 ]; then
    rm -rf "$LOCK" 2>/dev/null || true
  fi
  return "$rc"
}
trap cleanup EXIT

log "Cloning ${APEX_REPO} @ ${APEX_REF} ..."
# Keep git's own stderr: a 403, a proxy failure and a renamed tag are different
# problems and must not all surface as the same guess.
if ! clone_err="$(git clone --quiet --depth 1 --branch "$APEX_REF" "$APEX_REPO" "$TMP/apex" 2>&1)"; then
  err "failed to clone ${APEX_REPO} at tag ${APEX_REF} (no network, or tag does not exist)"
  [ -n "$clone_err" ] && err "git said: ${clone_err}"
  exit 1
fi

APEX_SHA="$(git -C "$TMP/apex" rev-parse HEAD)"
ok "Cloned ${APEX_REF} (${APEX_SHA})"

SRC="$TMP/apex/skills"
[ -d "$SRC" ] || { err "expected 'skills/' directory not found in APEX repo at ${APEX_REF}"; exit 1; }

# Pre-flight: verify every requested skill exists (with a SKILL.md) BEFORE we
# modify anything, so a partial/renamed upstream never leaves a half-applied state.
for s in "${APEX_SKILLS[@]}"; do
  if [ ! -f "$SRC/$s/SKILL.md" ]; then
    err "skill '$s' (or its SKILL.md) not found in APEX ${APEX_REF} — aborting, nothing changed"
    exit 1
  fi
done

# ---------------------------------------------------------------------------
# Vendor the skills, staged then swapped, so a copy that fails part-way cannot
# leave a skill deleted or half-copied. A failure in the swap loop itself can
# still leave mixed pins (earlier skills new, later ones old, APEX_VERSION old);
# re-running the script converges.
#
# Stage first: every skill is copied out of the clone into a staging directory
# beside SKILLS_DIR, so a failure here has not yet touched the vendored tree.
# The staging directory is a sibling of SKILLS_DIR rather than a child, so the
# agent's `file://.kiro/skills` + `**/SKILL.md` resource never sees a partial
# copy, and it is on the same filesystem, so the swap below is a rename.
#
# The PEEKS-owned skills are untouched for a structural reason, not because of
# the collision guard above: only the fixed names in APEX_SKILLS are ever
# removed or written, and no PEEKS name appears there. The guard is a static
# assertion that protects a FUTURE edit of either array.
# ---------------------------------------------------------------------------
# Serialize refreshes of the same checkout. The lock is held from here until
# exit, so it covers the sweep, the swap and the APEX_VERSION write. Without it
# a second run can put a skill back into SKILLS_DIR between this run's two
# renames, and `mv "$STAGE/$s" "$SKILLS_DIR/$s"` then moves the staged skill
# INSIDE that directory instead of replacing it. `mkdir` is atomic, and works on
# Linux and macOS where flock(1) may be missing. A lock left by a crashed run is
# reclaimed only when it is ours and its recorded PID is gone; an empty or
# unreadable PID (a peer between mkdir and the PID write) counts as held.
LOCK="$(dirname "${SKILLS_DIR:?}")/.apex-sync.lock"
LOCK_HELD=0
acquire_lock() {
  if mkdir "$LOCK" 2>/dev/null; then
    LOCK_HELD=1
    printf '%s\n' "$$" > "$LOCK/pid"
    return 0
  fi
  return 1
}
if ! acquire_lock; then
  holder="$(cat "$LOCK/pid" 2>/dev/null || true)"
  case "$holder" in
    ''|*[!0-9]*) holder_dead=0 ;;
    *) if ps -p "$holder" >/dev/null 2>&1; then holder_dead=0; else holder_dead=1; fi ;;
  esac
  if [ "$holder_dead" -eq 1 ] && [ -O "$LOCK" ]; then
    rm -rf "$LOCK" 2>/dev/null || true
    acquire_lock || { err "another refresh took the lock at $LOCK — retry once it finishes"; exit 1; }
  else
    err "another refresh of this checkout is running (lock $LOCK, pid ${holder:-unknown}) — retry once it finishes, or remove $LOCK by hand if no refresh is running"
    exit 1
  fi
fi

STAGE="$(dirname "${SKILLS_DIR:?}")/.apex-staging-$$"

# Our OWN staging path carries a live PID — ours — so no concurrent run can own
# it. Anything sitting there is from a crashed run whose PID has since been
# recycled to us, and it must go: `cp -R src dst` with an existing dst nests the
# copy inside it instead of replacing it. SKILLS_DIR is assigned from the repo
# root above and $$ is always digits, so this path is always
# <repo>/.kiro/.apex-staging-<digits> — never /, .kiro or .kiro/skills.
rm -rf "$STAGE" 2>/dev/null || true

# Sweep OLDER leftovers, but only ones provably ours and provably abandoned.
for stale in "$(dirname "$SKILLS_DIR")"/.apex-staging-*; do
  # The glob is literal when nothing matches, hence the -e test.
  if [ ! -e "$stale" ]; then continue; fi
  if [ "$stale" = "$STAGE" ]; then continue; fi
  stale_pid="${stale##*/.apex-staging-}"
  # A non-numeric suffix is not something this script created: leave it alone.
  case "$stale_pid" in
    ''|*[!0-9]*) continue ;;
  esac
  # Two independent conditions, because deleting a LIVE invocation's staging dir
  # destroys both its displaced original and its staged replacement, leaving
  # that run's skill missing outright:
  #   -O     never touch a directory belonging to another user.
  #   ps -p  existence regardless of owner. NOT kill -0, which returns EPERM for
  #          a live process we do not own -- indistinguishable from "no such
  #          process", so it reports a live foreign peer as gone.
  if [ -O "$stale" ] && ! ps -p "$stale_pid" >/dev/null 2>&1; then
    # A staging dir kept by cleanup because a restore failed holds the ONLY
    # copy of a displaced original. Leave it, and say where it is.
    orphan=""
    for orig in "$stale"/.replaced-*; do
      [ -e "$orig" ] || continue
      if [ ! -e "$SKILLS_DIR/${orig##*/.replaced-}" ]; then orphan="$orig"; break; fi
    done
    if [ -n "$orphan" ]; then
      err "keeping $stale: it holds the only copy of a skill ($orphan) — restore it by hand"
      continue
    fi
    rm -rf "$stale" 2>/dev/null || true
  fi
done
mkdir -p "$STAGE"

for s in "${APEX_SKILLS[@]}"; do
  cp -R "$SRC/$s" "$STAGE/$s"
done
ok "staged ${#APEX_SKILLS[@]} skills"

# Swap into place with renames only, never a recursive delete.
#
# `rm -rf` walks the tree and can abort PART WAY on an undeletable child (a
# read-only subdirectory, an immutable file), leaving a half-removed skill. A
# rename cannot: it either happens or it does not, so a failure here leaves
# either the old skill or the new one in place, never a mangled one. The
# displaced original stays inside the staging directory and the EXIT trap
# removes it; no `rmdir` here, because a non-empty staging dir would then abort
# an otherwise COMPLETED vendor under `set -e`, before APEX_VERSION is written.
for s in "${APEX_SKILLS[@]}"; do
  if [ -e "${SKILLS_DIR:?}/$s" ]; then
    mv "$SKILLS_DIR/$s" "$STAGE/.replaced-$s"
  fi
  mv "$STAGE/$s" "$SKILLS_DIR/$s"
  ok "vendored $s"
done

# ---------------------------------------------------------------------------
# Record pinned provenance (tag + commit SHA) for auditability.
# ---------------------------------------------------------------------------
cat > "$SKILLS_DIR/APEX_VERSION" <<EOF
# APEX skills vendored into PEEKS — generated by scripts/sync-apex-skills.sh.
# DO NOT EDIT BY HAND. Refresh by bumping APEX_REF in the script and re-running.
repo=${APEX_REPO}
tag=${APEX_REF}
commit=${APEX_SHA}
skills=${APEX_SKILLS[*]}
EOF
ok "wrote $SKILLS_DIR/APEX_VERSION"

log "Done — vendored ${#APEX_SKILLS[@]} APEX skills at ${APEX_REF} into .kiro/skills/"
