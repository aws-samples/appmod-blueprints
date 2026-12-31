#!/usr/bin/env bash
# Authenticate to Backstage via Keycloak OIDC and return a Backstage identity token.
# Usage:
#   source backstage-auth.sh          # sets BS_TOKEN
#   backstage_get_token               # prints token to stdout
#   backstage_scaffolder "template:default/cicd-pipeline-gitops" '{"appname":"rust",...}'
#
# Requires: BACKSTAGE_URL, USER1_PASSWORD
#
# curl verifies every certificate. For a private CA, export CURL_CA_BUNDLE=/path/to/ca.pem.
# "curl exit 60" in a message below means that the certificate was not accepted.
#
# Safe to source from an interactive bash or zsh. This file is meant to be
# sourced, so it must not change the caller's shell options: a top-level
# `set -euo pipefail` here used to stay on in the caller's terminal, and the next
# unset variable or failing command (or a failed token fetch during the source
# itself) closed the terminal with exit code 1 ("parameter not set" in zsh).
# Strict mode now lives inside the functions, whose bodies run in a subshell
# `( ... )`, so it never reaches the caller.

backstage_get_token() (
  set -euo pipefail
  local COOKIE_JAR BS_TMP
  # One private directory per call for the login steps. Fixed /tmp paths let two
  # concurrent calls overwrite each other's files, and the first call's trap deleted
  # the second's. The explicit check is needed because set -e cannot be relied on
  # here: backstage_template_status calls this function with `|| true`, where every
  # shell ignores set -e, and bash 4.3 to 5.2 and zsh 5.9 also ignore it in
  # the `if` condition of the source block below (bash 3.2 honours it there). An empty
  # BS_TMP would put the files at the filesystem root.
  if ! BS_TMP=$(mktemp -d "${TMPDIR:-/tmp}/backstage-auth.XXXXXX") || [ -z "${BS_TMP}" ] || [ ! -d "${BS_TMP}" ]; then
    echo "backstage-auth: cannot create a temporary directory" >&2; exit 1
  fi
  COOKIE_JAR="${BS_TMP}/_bs_cookies.txt"
  # The body is a subshell, so an EXIT trap cleans up on return in both bash and
  # zsh (`trap ... RETURN` is bash-only). The path is expanded now and quoted
  # with printf %q, so a TMPDIR that contains spaces or quotes is removed too.
  trap "rm -rf $(printf %q "${BS_TMP}")" EXIT
  # zsh does not run an EXIT trap when the shell is killed by a signal, so a Ctrl-C or a
  # kill during the login left ${BS_TMP} behind — and it holds the token frame. Measured
  # on zsh 5.9: INT and TERM leaked, HUP already cleaned up; bash 5.2 cleaned up on all
  # three. Turning each signal into an exit makes the EXIT trap above run in both shells,
  # and covers HUP too rather than relying on the one case that happened to work. The
  # codes are the conventional 128+signo.
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP

  # Every step checks its own result, because set -e is ignored on the call paths named
  # above. A message names the step and what was missing, never a URL, a header or a page:
  # those can hold the authorization code, the password form or the token.
  _bs_fail() { echo "backstage-auth: $1 failed: $2" >&2; exit 1; }

  if [ -z "${BACKSTAGE_URL:-}" ] || [ -z "${USER1_PASSWORD:-}" ]; then
    _bs_fail "login setup" "BACKSTAGE_URL and USER1_PASSWORD must both be set"
  fi

  # Step 1: Session cookie
  curl -sL -c "${COOKIE_JAR}" "${BACKSTAGE_URL}" -o /dev/null ||
    _bs_fail "login step 1 (open Backstage)" "no answer from BACKSTAGE_URL (curl exit $?)"

  # Step 2: Start OIDC. MUST persist cookies (-c): /start rotates connect.sid and stores
  # the OAuth authorization-request details server-side keyed by that session id. Without
  # -c the rotated connect.sid is dropped, so the callback below runs against a session
  # that has no OAuth state and Backstage fails with "did not find expected authorization
  # request details in session" -> "Missing session cookie".
  # Steps 2 and 4 read a redirect without following it. curl then exits non-zero on
  # success (-L with --max-redirs 0), so check the Location value, not curl's exit code.
  curl -sL -b "${COOKIE_JAR}" -c "${COOKIE_JAR}" \
    "${BACKSTAGE_URL}/api/auth/keycloak-oidc/start?scope=openid%20profile%20email&env=production" \
    -H "X-Requested-With: XMLHttpRequest" \
    --max-redirs 0 -D "${BS_TMP}/_bs_s2.txt" -o /dev/null 2>/dev/null || true

  local KC_URL FORM_ACTION CALLBACK RC=0
  KC_URL=$(grep -i "^location:" "${BS_TMP}/_bs_s2.txt" 2>/dev/null | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r\n') || true
  [ -n "${KC_URL}" ] || _bs_fail "login step 2 (start OIDC)" "Backstage returned no redirect to Keycloak"

  # Step 3: Get Keycloak login form
  curl -sL "${KC_URL}" -b "${COOKIE_JAR}" -c "${COOKIE_JAR}" -o "${BS_TMP}/_bs_s3.txt" ||
    _bs_fail "login step 3 (get the Keycloak login page)" "no answer from Keycloak (curl exit $?)"
  FORM_ACTION=$(grep -o 'action="[^"]*"' "${BS_TMP}/_bs_s3.txt" | head -1 | sed 's/action="//;s/"//' | sed 's/&amp;/\&/g') || true
  [ -n "${FORM_ACTION}" ] || _bs_fail "login step 3 (get the Keycloak login page)" "the page has no login form"

  # Step 4: Submit credentials -> Keycloak issues a 302 back to the Backstage callback
  # Secrets reach curl on stdin, never as an argument: other users can read arguments in
  # ps. printf is a shell builtin, and unlike echo or <<< it adds no newline to the password.
  printf '%s' "${USER1_PASSWORD}" | curl -sL -X POST "${FORM_ACTION}" \
    -b "${COOKIE_JAR}" -c "${COOKIE_JAR}" \
    --data-urlencode "username=user1" \
    --data-urlencode "password@-" \
    --max-redirs 0 -D "${BS_TMP}/_bs_s4.txt" -o /dev/null 2>/dev/null || RC=$?
  CALLBACK=$(grep -i "^location:" "${BS_TMP}/_bs_s4.txt" 2>/dev/null | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r\n') || true
  [ -n "${CALLBACK}" ] || _bs_fail "login step 4 (submit credentials)" "Keycloak returned no redirect to Backstage (check USER1_PASSWORD; curl exit ${RC})"

  # Step 5: Hit the callback (handler/frame) with the preserved session cookie. Backstage
  # exchanges the code and embeds the identity token in the returned HTML frame, which the
  # browser flow would postMessage back to the opener. The URL holds the authorization code,
  # so it goes in as a curl config line on stdin (\ and " escaped), not as an argument.
  RC=0
  printf '%s\n' "${CALLBACK}" | sed 's/[\\"]/\\&/g; s/^/url = "/; s/$/"/' |
    curl -sL -K - -b "${COOKIE_JAR}" -c "${COOKIE_JAR}" -o "${BS_TMP}/_bs_frame.txt" 2>/dev/null || RC=$?
  [ -s "${BS_TMP}/_bs_frame.txt" ] || _bs_fail "login step 5 (Backstage callback)" "no page returned (curl exit ${RC})"

  # Step 6: Extract the Backstage identity token from the frame's authResponse payload.
  # An empty token is a failure too: Backstage answers a refused sign-in with an error
  # payload that has no token.
  python3 -c '
import json, re, sys, urllib.parse
try:
    html = open(sys.argv[1], encoding="utf-8", errors="replace").read()
    payload = re.search(r"decodeURIComponent\(\x27([^\x27]+)\x27\)", html).group(1)
    token = json.loads(urllib.parse.unquote(payload))["response"]["backstageIdentity"]["token"]
    if not isinstance(token, str) or not token.strip():
        raise ValueError
    print(token)
except Exception:  # no traceback: the page can hold a token
    sys.exit(1)
' "${BS_TMP}/_bs_frame.txt" ||
    _bs_fail "login step 6 (read the token)" "the callback page has no Backstage identity token"
)

backstage_scaffolder() (
  set -euo pipefail
  local TEMPLATE_REF="$1"
  local VALUES="$2"
  local TOKEN
  # Explicit, because set -e is ignored when a caller uses this function in a condition.
  # Exit code 1, not 2: 2 means the POST was refused.
  TOKEN=$(backstage_get_token) || exit 1

  # Fail at once when the POST is refused. A 503 (catalog not started, e.g. the backend
  # failed with MigrationLocked) or a 404 (template not in the catalog) used to yield
  # id=null, and the loop below then polled tasks/null for ~300 s before failing with
  # no hint of the cause. Exit code 2 = the POST itself failed; the HTTP code and the
  # start of the error body are printed on stderr as
  # "backstage_scaffolder: POST ... returned HTTP <code>: <body>".
  local RESP CODE BODY TASK_ID
  RESP=$(printf 'Authorization: Bearer %s\n' "${TOKEN}" |
    curl -sLk --max-time 60 -w '\n%{http_code}' -X POST "${BACKSTAGE_URL}/api/scaffolder/v2/tasks" \
    -H @- \
    -H "Content-Type: application/json" \
    -d "{\"templateRef\": \"${TEMPLATE_REF}\", \"values\": ${VALUES}}" 2>/dev/null || true)
  CODE=$(printf '%s\n' "$RESP" | tail -n 1)
  BODY=$(printf '%s\n' "$RESP" | sed '$d')
  case "$CODE" in [0-9][0-9][0-9]) ;; *) CODE=000 ;; esac
  TASK_ID=$(printf '%s' "$BODY" | jq -r '.id // empty' 2>/dev/null || true)
  case "$CODE" in
    2??) ;;
    *) TASK_ID="" ;;
  esac
  if [ -z "$TASK_ID" ] || [ "$TASK_ID" = "null" ]; then
    printf 'backstage_scaffolder: POST %s/api/scaffolder/v2/tasks returned HTTP %s: %.500s\n' \
      "$BACKSTAGE_URL" "$CODE" "$(printf '%s' "$BODY" | tr '\r\n' '  ')" >&2
    return 2
  fi

  echo "Task ID: ${TASK_ID}" >&2

  local task_url="${BACKSTAGE_URL}/api/scaffolder/v2/tasks/${TASK_ID}"
  local deadline remaining request_timeout delay STATUS
  deadline=$(( $(date +%s) + 600 ))
  while :; do
    remaining=$(( deadline - $(date +%s) ))
    if [ "$remaining" -le 0 ]; then break; fi
    request_timeout=$(( remaining < 20 ? remaining : 20 ))
    STATUS=$(printf 'Authorization: Bearer %s\n' "${TOKEN}" |
      curl -fsSLk --max-time "$request_timeout" "$task_url" \
      -H @- | jq -er '.status | strings') || STATUS=unavailable
    echo "  status: ${STATUS}" >&2
    case "${STATUS}" in
      completed) echo "${TASK_ID}"; return 0 ;;
      failed|cancelled) echo "${TASK_ID}"; return 1 ;;
    esac

    # Leave one second for the final status request when close to the deadline.
    remaining=$(( deadline - $(date +%s) ))
    if [ "$remaining" -le 1 ]; then break; fi
    delay=$(( remaining > 10 ? 10 : remaining - 1 ))
    sleep "$delay"
  done
  echo "backstage_scaffolder: timed out waiting for task ${TASK_ID} (10-minute polling budget)" >&2
  local last_step
  last_step=$(printf 'Authorization: Bearer %s\n' "${TOKEN}" |
    curl -fsSLk --max-time 5 "$task_url/events" -H @- |
    jq -er 'last(.[] | .body.stepId? | strings | select(length > 0))') || last_step=""
  printf '  Last recorded scaffold step: %s\n' "${last_step:-unavailable}" >&2
  echo "${TASK_ID}"; return 1
)

# Print the HTTP code of an AUTHENTICATED catalog read of a template (default
# cicd-pipeline-gitops), following redirects. 200 means the backend started and the
# catalog serves the template. An unauthenticated request is not a health signal: it
# gets 401 on the scaffolder and 302 (login redirect) on the catalog whether or not the
# backend started.
#   backstage_template_status [template-name]   -> e.g. 200, 404, 503, 000
# A failed login still prints one HTTP code (401 from Backstage); its step is on stderr.
backstage_template_status() (
  set -uo pipefail
  local NAME="${1:-cicd-pipeline-gitops}" TOKEN CODE
  TOKEN=$(backstage_get_token || true)
  CODE=$(printf 'Authorization: Bearer %s\n' "${TOKEN}" |
    curl -sLk -o /dev/null -w '%{http_code}' --max-time 20 \
    -H @- \
    "${BACKSTAGE_URL}/api/catalog/entities/by-name/template/default/${NAME}" 2>/dev/null || true)
  case "$CODE" in [0-9][0-9][0-9]) echo "$CODE" ;; *) echo 000 ;; esac
)

# When sourced, export BS_TOKEN for direct use
if [[ "${BASH_SOURCE[0]:-}" == "${0}" ]] || [[ "${ZSH_EVAL_CONTEXT:-}" == "toplevel" ]]; then
  set -euo pipefail
  backstage_get_token
else
  export BS_TOKEN
  if BS_TOKEN=$(backstage_get_token) && [ -n "$BS_TOKEN" ]; then
    echo "BS_TOKEN set (${#BS_TOKEN} chars)" >&2
  else
    echo "backstage-auth: no Backstage token (check BACKSTAGE_URL and USER1_PASSWORD); BS_TOKEN is empty" >&2
  fi
fi
