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
#     A lock left by a crashed run is never removed automatically: the script
#     refuses and names the lock, and removing it is a manual recovery step.
#   - A crashed run's staging dir that holds the only copy of a skill is kept,
#     and every refresh refuses (non-zero, nothing changed) until it is
#     restored by hand, so a retry can never sweep that copy away.
#   - PEEKS-local edits to vendored files survive a refresh: each patch under
#     scripts/apex-patches/<skill>/ is re-applied to the staged copy, and a
#     patch that no longer applies aborts the run with the vendored tree
#     untouched, so an upstream rewording is reported, never silently dropped.
#   - No hardcoded account IDs, regions, or other environment-specific values.
#
# NOT guaranteed: removing a skill from APEX_SKILLS does not prune its already
# vendored directory. Delete it by hand in the same commit, or APEX_VERSION's
# `skills=` line will stop listing a directory that is still on disk. (A patch
# directory left behind for that skill IS caught: the run aborts and names it.)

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

# Sync-edit layout guard. Checked here, with the other purely local checks, so a
# misplaced patch is refused before the clone, the lock and the staging.
#
# The ONLY shape the apply loop below reaches is
# scripts/apex-patches/<skill>/<name>.patch, with <skill> in APEX_SKILLS. Every
# other shape is named as an error rather than skipped, because a sync edit that
# is never applied is also never noticed — which is the exact way the awsTags
# note was lost in the first place. Refused: an entry at the top level that is
# not a directory, a directory whose name is not vendored, a file inside one
# that is not a *.patch, and anything nested deeper.
#
# The walk uses `find`, so a dot-prefixed entry is seen too; a shell glob would
# skip it and leave the same silent hole.
PATCH_DIR="$REPO_ROOT/scripts/apex-patches"

if [ -d "$PATCH_DIR" ]; then
  while IFS= read -r entry; do
    [ -n "$entry" ] || continue
    rel="${entry#"$PATCH_DIR"/}"
    case "$rel" in
      */*)
        # A nested directory lands here too: `find` emits it before its children
        # and `LC_ALL=C sort` keeps that order, since the parent path is a
        # prefix of them, so the not-a-regular-file arm refuses it first.
        if [ ! -f "$entry" ]; then
          err "scripts/apex-patches/$rel is not a regular file — a sync edit is scripts/apex-patches/<skill>/<name>.patch, with no directory below <skill>/ — aborting, nothing changed"
          exit 1
        fi
        # The apply loop reads "$PATCH_DIR/<skill>"/*.patch, a PATHNAME glob,
        # whose leading `*` does not match a leading dot. `case` below is a
        # STRING match, where it does, so a dot-prefixed name has to be refused
        # explicitly — otherwise this guard passes a file the loop cannot reach.
        case "${rel##*/}" in
          .*)
            err "scripts/apex-patches/$rel is dot-prefixed, so the apply loop's *.patch glob never reads it — rename it or remove it — aborting, nothing changed"
            exit 1
            ;;
        esac
        case "$rel" in
          *.patch) ;;
          *)
            err "scripts/apex-patches/$rel does not end in .patch, so the apply loop never reads it — rename it or remove it — aborting, nothing changed"
            exit 1
            ;;
        esac
        ;;
      *)
        if [ ! -d "$entry" ]; then
          err "scripts/apex-patches/$rel is not a directory — a sync edit must live in scripts/apex-patches/<skill>/, or nothing ever applies it — aborting, nothing changed"
          exit 1
        fi
        pknown=0
        for s in "${APEX_SKILLS[@]}"; do
          [ "$s" = "$rel" ] && { pknown=1; break; }
        done
        if [ "$pknown" -eq 0 ]; then
          err "patch directory '$rel' names a skill that is not in APEX_SKILLS — aborting, nothing changed"
          err "remove $entry, or add '$rel' back to APEX_SKILLS"
          exit 1
        fi
        ;;
    esac
  done < <(find "$PATCH_DIR" -mindepth 1 | LC_ALL=C sort)
fi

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
# Linux and macOS where flock(1) may be missing.
#
# A lock that exists is never removed here, even when its recorded PID is gone.
# Checking the PID and removing the lock are two steps, so two runs that both
# found the same dead PID could each remove the lock, and the second removal
# would delete the lock the first one had just taken. Removing a lock left by a
# crashed run is therefore a manual recovery step: the refusal below names the
# lock and the PID it records.
LOCK="$(dirname "${SKILLS_DIR:?}")/.apex-sync.lock"
LOCK_HELD=0
if mkdir "$LOCK" 2>/dev/null; then
  LOCK_HELD=1
  printf '%s\n' "$$" > "$LOCK/pid"
else
  holder="$(cat "$LOCK/pid" 2>/dev/null || true)"
  err "another refresh of this checkout holds the lock $LOCK (pid ${holder:-unknown}) — retry once it finishes. If no refresh is running (a crashed run), remove $LOCK by hand, then retry"
  exit 1
fi

# Sweep leftovers of crashed runs. The lock is held, so no other refresh of
# this checkout is running and none of these directories is in use. Never
# touched: a symlink, a directory owned by another user, and a directory that
# holds a displaced original whose live path is empty. That last one is the
# only copy of a skill (a run that crashed between its two renames, or whose
# restore failed), so it is kept and reported, and the refresh then stops.
#
# Stopping matters: installing the replacement would give that skill a live
# path again, so the NEXT sweep would no longer see an orphan and would delete
# the leftover, i.e. the only copy of the original. So the run exits non-zero
# while any orphan is waiting, before anything is staged or swapped, and keeps
# refusing until the operator has restored or removed it.
orphans=0
for stale in "$(dirname "$SKILLS_DIR")"/.apex-staging-*; do
  # The glob is literal when nothing matches, hence the -e test.
  if [ ! -e "$stale" ] || [ -L "$stale" ] || [ ! -O "$stale" ]; then continue; fi
  orphan=""
  for orig in "$stale"/.replaced-*; do
    [ -e "$orig" ] || continue
    if [ ! -e "$SKILLS_DIR/${orig##*/.replaced-}" ]; then orphan="$orig"; break; fi
  done
  if [ -n "$orphan" ]; then
    err "keeping $stale: it holds the only copy of a skill ($orphan) — restore it by hand"
    orphans=$((orphans + 1))
    continue
  fi
  rm -rf "$stale" 2>/dev/null || true
done
if [ "$orphans" -ne 0 ]; then
  err "refresh stopped, nothing changed: move each displaced skill above back into $SKILLS_DIR (or remove its staging dir if it is not wanted), then retry"
  exit 1
fi

# A fresh, uniquely named staging directory. Its name does not come from the
# PID, so a recycled PID can never point this run at a crashed run's leftover
# (which may hold the only copy of a skill), and `cp -R` below always copies
# into an empty directory.
STAGE="$(mktemp -d "$(dirname "${SKILLS_DIR:?}")/.apex-staging-XXXXXX")"

for s in "${APEX_SKILLS[@]}"; do
  cp -R "$SRC/$s" "$STAGE/$s"
done
ok "staged ${#APEX_SKILLS[@]} skills"

# ---------------------------------------------------------------------------
# Re-apply the PEEKS-local edits to the staged tree.
#
# A vendored file belongs to upstream, so a local edit to it is reverted by the
# next refresh unless it is recorded as a patch here. Patches are applied to the
# STAGED copy, before anything in place is replaced, so a patch that no longer
# applies aborts the run with the vendored tree untouched: upstream rewording
# the region is reported at bump time instead of silently dropping the edit.
#
# Keep this set small. A patch is for a fact that is true of THIS platform and
# wrong upstream; anything of general value belongs in a pull request to APEX,
# and the patch is then dropped once the pin carries the change.
#
# The layout of PATCH_DIR was validated with the other local checks, before the
# clone: every entry here is a <skill>/ directory whose name is in APEX_SKILLS.
# ---------------------------------------------------------------------------
patch_count=0
for s in "${APEX_SKILLS[@]}"; do
  [ -d "$PATCH_DIR/$s" ] || continue
  for p in "$PATCH_DIR/$s"/*.patch; do
    # The glob is literal when nothing matches, hence the -e test.
    [ -e "$p" ] || continue
    if ! apply_err="$(git -C "$STAGE/$s" apply -p1 "$p" 2>&1)"; then
      err "sync edit $(basename "$p") no longer applies to '$s' at ${APEX_REF} — aborting, nothing changed"
      [ -n "$apply_err" ] && err "git apply said: ${apply_err}"
      err "either regenerate the patch against the new upstream text (see README, 'APEX sync edits'), or drop it if upstream now carries the change"
      exit 1
    fi
    patch_count=$((patch_count + 1))
    ok "applied sync edit $(basename "$p") to $s"
  done
done
[ "$patch_count" -eq 0 ] || ok "re-applied ${patch_count} PEEKS-local sync edit(s)"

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
