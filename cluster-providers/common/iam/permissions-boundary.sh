#!/bin/sh
# Platform IAM permissions boundary: one customer-managed policy, <prefix>-permissions-boundary,
# set as the permissions boundary of the roles the in-cluster controllers create (opt-in,
# hub.iam.permissionsBoundary). A boundary caps a role's effective permissions whatever
# policies, inline or managed, are attached to it.
#
#   permissions-boundary.sh arn    <account-id> <prefix>
#   permissions-boundary.sh ensure <account-id> <prefix> <document.json>
#   permissions-boundary.sh verify <account-id> <prefix> <document.json>
#   permissions-boundary.sh delete <account-id> <prefix>
#
# The name is stable: roles reference the boundary by ARN, so a changed document becomes a
# new default version of the same policy (CreatePolicyVersion), not a new policy. IAM keeps at
# most 5 versions: the oldest non-default one is deleted first when 5 exist.
# ensure: idempotent; create when absent, new default version when the document differs.
# verify: read-only; exit 1 when the policy is absent or its default document differs.
# delete: NoSuchEntity is success. A boundary still set on a role makes DeletePolicy fail
#   (DeleteConflict): it is never removed from a role here.
# Every error other than NoSuchEntity is fatal (exit 1).
set -eu

usage() { echo "usage: $0 arn <account-id> <prefix> | ensure|verify <account-id> <prefix> <document.json> | delete <account-id> <prefix>" >&2; exit 2; }

CMD=${1:-}
case "$CMD" in
  arn|delete) [ $# -eq 3 ] || usage ;;
  ensure|verify) [ $# -eq 4 ] || usage ;;
  *) usage ;;
esac
ACCT=$2; PREFIX=$3
if [ -z "$ACCT" ] || [ -z "$PREFIX" ]; then usage; fi
NAME="${PREFIX}-permissions-boundary"
ARN="arn:aws:iam::${ACCT}:policy/${NAME}"
if [ "$CMD" = arn ]; then echo "$ARN"; exit 0; fi

ERRF=$(mktemp)
trap 'rm -f "$ERRF"' EXIT
# iam <args>: 0 on success, 3 on NoSuchEntity, 1 on any other error (stderr printed).
iam() {
  if aws iam "$@" 2>"$ERRF"; then return 0; fi
  if grep -q NoSuchEntity "$ERRF"; then return 3; fi
  cat "$ERRF" >&2
  return 1
}

# default_document: the default version's document of $ARN (JSON); rc 3 when absent.
default_document() {
  VID=$(iam get-policy --policy-arn "$ARN" --query Policy.DefaultVersionId --output text) || return $?
  iam get-policy-version --policy-arn "$ARN" --version-id "$VID" --query PolicyVersion.Document --output json
}

# same_document <current-json> <file>: 0 equal, 1 different, 2 error (never read as different).
same_document() {
  printf '%s' "$1" | python3 -c '
import json, sys, urllib.parse
try:
    cur = json.loads(sys.stdin.read())
    if isinstance(cur, str):
        cur = json.loads(urllib.parse.unquote(cur))
    want = json.load(open(sys.argv[1]))
except Exception as e:
    sys.stderr.write("cannot compare policy documents: %s\n" % e)
    sys.exit(2)
sys.exit(0 if cur == want else 1)
' "$2"
}

if [ "$CMD" = delete ]; then
  rc=0
  # shellcheck disable=SC2016  # JMESPath backticks
  VERSIONS=$(iam list-policy-versions --policy-arn "$ARN" \
    --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text) || rc=$?
  if [ "$rc" -eq 3 ]; then echo "  ✓ $NAME absent"; exit 0; fi
  [ "$rc" -eq 0 ] || { echo "ERROR: aws iam list-policy-versions failed for $ARN" >&2; exit 1; }
  for V in $VERSIONS; do
    [ "$V" = None ] && continue
    rc=0; iam delete-policy-version --policy-arn "$ARN" --version-id "$V" || rc=$?
    [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || { echo "ERROR: aws iam delete-policy-version failed for $ARN $V" >&2; exit 1; }
  done
  rc=0; iam delete-policy --policy-arn "$ARN" || rc=$?
  [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || { echo "ERROR: aws iam delete-policy failed for $ARN (still the boundary of a role?)" >&2; exit 1; }
  echo "  ✓ deleted $NAME"
  exit 0
fi

DOC=$4
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$DOC" 2>/dev/null \
  || { echo "ERROR: policy document $DOC is not readable JSON" >&2; exit 1; }

rc=0; CURRENT=$(default_document) || rc=$?
if [ "$rc" -eq 3 ]; then
  if [ "$CMD" = verify ]; then echo "✗ $NAME does not exist" >&2; exit 1; fi
  iam create-policy --policy-name "$NAME" --policy-document "file://$DOC" \
    --description "Platform permissions boundary for controller-created roles (task install)" >/dev/null \
    || { echo "ERROR: aws iam create-policy failed for $NAME" >&2; exit 1; }
  echo "  ✓ created $NAME"
  exit 0
fi
[ "$rc" -eq 0 ] || { echo "ERROR: could not read $ARN" >&2; exit 1; }

src=0; same_document "$CURRENT" "$DOC" || src=$?
case "$src" in
  0) echo "  ✓ $NAME up to date"; exit 0 ;;
  1) ;;
  *) echo "ERROR: cannot compare the document of $ARN" >&2; exit 1 ;;
esac
if [ "$CMD" = verify ]; then echo "✗ $NAME has another document; re-run task privileged:pre" >&2; exit 1; fi

# shellcheck disable=SC2016  # JMESPath backticks
OLDEST=$(iam list-policy-versions --policy-arn "$ARN" \
  --query 'length(Versions) >= `5` && sort_by(Versions[?IsDefaultVersion==`false`], &CreateDate)[0].VersionId || `""`' \
  --output text) || { echo "ERROR: aws iam list-policy-versions failed for $ARN" >&2; exit 1; }
case "$OLDEST" in ''|None|False|false) ;; *)
  iam delete-policy-version --policy-arn "$ARN" --version-id "$OLDEST" \
    || { echo "ERROR: could not delete the oldest version $OLDEST of $ARN" >&2; exit 1; } ;;
esac
iam create-policy-version --policy-arn "$ARN" --policy-document "file://$DOC" --set-as-default >/dev/null \
  || { echo "ERROR: aws iam create-policy-version failed for $ARN" >&2; exit 1; }
echo "  ✓ $NAME: new default version"
