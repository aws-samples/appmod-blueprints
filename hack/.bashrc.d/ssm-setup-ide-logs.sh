ssm-setup-ide-logs() {
    local log_path=$(sudo find /var/lib/amazon/ssm -path "*/document/orchestration/*/awsrunShellScript/SetupIDE/stdout" 2>/dev/null | head -1)
    
    if [[ -n "$log_path" ]]; then
        sudo cat "$log_path"
    else
        echo "SetupIDE logs not found"
        return 1
    fi
}

argocd-sync() {
    local script_dir="/home/ec2-user/environment/platform-on-eks-workshop/scripts"
    
    # Source colors
    source "$script_dir/colors.sh"
    
    kubectl config use-context peeks-hub > /dev/null 2>&1
    
    print_info "Running ArgoCD recovery..."
    bash "$script_dir/recover-argocd-apps.sh"
    
    echo ""
    print_info "Final ArgoCD Applications Status:"
    echo "----------------------------------------"
    # ArgoCD apps live on the hub cluster. Force the hub context — after init the
    # current kubeconfig context is often peeks-spoke-prod, where there are no
    # argocd Applications, which made this report "0 applications".
    local hub_ctx="${RESOURCE_PREFIX:-peeks}-hub"
    kubectl --context "$hub_ctx" get applications -n argocd -o json | jq -r '.items[] | "\(.metadata.name)|\(.status.sync.status // "Unknown")|\(.status.health.status // "Unknown")|\(.status.operationState.phase // "")|\(.status.operationState.message // .status.conditions[]?.message // "" | gsub("\n"; " "))"' | \
    while IFS='|' read -r name sync health operation message; do
        if [ "$health" = "Healthy" ] && { [ "$sync" = "Synced" ] || [ "$operation" = "Succeeded" ]; }; then
            print_success "$name: OK"
        else
            print_error "$name: KO - $sync/$health"
        fi
    done
    echo "----------------------------------------"
}

check-ray-build() {
    ~/environment/platform-on-eks-workshop/scripts/check-ray-build.sh
}

check-workshop-setup() {
    ~/environment/platform-on-eks-workshop/scripts/check-workshop-setup.sh
}

trigger-devlake() {
    local TEAM=${1:-rust}
    BP_ID=$(kubectl get configmap devlake-webhook-id -n team-$TEAM -o jsonpath='{.data.DEVLAKE_BP_ID}')
    kubectl port-forward svc/devlake-lake -n devlake 9090:8080 &
    PF_PID=$!
    sleep 2
    curl -X POST "http://localhost:9090/blueprints/$BP_ID/trigger" -H "Content-Type: application/json" -d '{"skipCollectors":false,"fullSync":false}'
    kill $PF_PID
}

argocd-refresh-token() {
    local script_dir="${WORKSPACE_PATH:-/home/ec2-user/environment}/${WORKING_REPO:-platform-on-eks-workshop}/scripts"
    local server_url
    server_url=$(aws eks describe-capability --cluster-name "${RESOURCE_PREFIX:-peeks}-hub" --capability-name argocd --query 'capability.configuration.argoCd.serverUrl' --output text 2>/dev/null)

    if [[ -z "$server_url" || "$server_url" == "None" ]]; then
        echo "ERROR: Could not get ArgoCD server URL" >&2
        return 1
    fi

    echo "Retrieving ArgoCD token via SSO (this may take ~30s)..." >&2
    local token
    # Use USER1_PASSWORD (Keycloak user password) not IDE_PASSWORD (code-server password).
    # They are seeded from different sources and may differ.
    local kc_password="${USER1_PASSWORD:-${USER_PASSWORD:-$IDE_PASSWORD}}"
    token=$(python3 "$script_dir/argocd_token_automation.py" \
        --url "$server_url" \
        --username "user1" \
        --password "${kc_password}" \
        --output token 2>/tmp/argocd-token-debug.log)

    # IAM Identity Center is one per account. With IDC_CONFIGURE_SKIP=true (setup-env writes it to
    # platform.sh) it may be federated to another stack's Keycloak, and the fallback below would
    # re-point it to this stack's Keycloak and break that stack's SSO. Leave it alone.
    if [[ "${IDC_CONFIGURE_SKIP:-false}" == "true" ]] && [[ -z "$token" || "$token" == "Failed to retrieve token" ]]; then
        echo "IDC_CONFIGURE_SKIP=true: IDC-Keycloak federation not reconfigured, IAM Identity Center not touched." >&2
        echo "To get a token, set USER1_PASSWORD to user1's password in the Keycloak that Identity Center federates to, and rerun argocd-refresh-token." >&2
    # Remote install: the CodeBuild install configured Identity Center (this IDE role has no
    # sso/identitystore right). Never retry the configuration from here.
    elif [[ "${IDC_CONFIGURE_REMOTE:-false}" == "true" ]] && [[ -z "$token" || "$token" == "Failed to retrieve token" ]]; then
        echo "IDC_CONFIGURE_REMOTE=true: Identity Center is configured by the CodeBuild install, not from this IDE." >&2
        echo "Check SSM /${RESOURCE_PREFIX:-peeks}/idc-status (SUCCESS or FAILED) and the CodeBuild log /aws/codebuild/${RESOURCE_PREFIX:-peeks}-install; set USER1_PASSWORD to user1's password and rerun argocd-refresh-token." >&2
    # If token retrieval failed, try configuring IDC-Keycloak federation first
    elif [[ -z "$token" || "$token" == "Failed to retrieve token" ]]; then
        echo "Token retrieval failed. Checking IDC-Keycloak federation..." >&2

        local idc_instance_arn idc_instance_id domain_name keycloak_admin_password
        # Two regions, as idc:configure (workshop/Taskfile.yaml) uses them: Identity Center's own
        # (identityCenter.region in config.local.yaml, the workshop's when unset, empty or null)
        # for the instance lookup and --region; the workshop stack's for --workshop-region, where
        # the credentials Lambda and its parameter live.
        local workshop_region idc_region
        workshop_region="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || echo us-west-2)}}"
        idc_region=$(yq '.identityCenter.region' "${script_dir%/scripts}/config.local.yaml" 2>/dev/null || echo "")
        case "$idc_region" in ""|null) idc_region="$workshop_region" ;; esac
        idc_instance_arn=$(aws sso-admin list-instances --region "$idc_region" --query 'Instances[0].InstanceArn' --output text 2>/dev/null || echo "None")
        if [[ -n "$idc_instance_arn" && "$idc_instance_arn" != "None" ]]; then
            idc_instance_id=$(echo "$idc_instance_arn" | grep -oP '[0-9a-f]{16}$' || echo "")
            [[ -z "$idc_instance_id" ]] && idc_instance_id=$(echo "$idc_instance_arn" | awk -F'/' '{print $NF}' | sed 's/^ssoins-//')
        fi

        domain_name=$(kubectl get secret ${RESOURCE_PREFIX:-peeks}-hub-cluster -n argocd -o jsonpath='{.metadata.annotations.ingress_domain_name}' 2>/dev/null || echo "")
        [[ -z "$domain_name" || "$domain_name" == "null" ]] && \
            domain_name=$(aws cloudfront list-distributions --query "DistributionList.Items[?contains(Origins.Items[0].Id, 'http-origin')].DomainName | [0]" --output text 2>/dev/null || echo "")

        keycloak_admin_password=$(kubectl get secret keycloak-config -n keycloak -o jsonpath='{.data.KC_BOOTSTRAP_ADMIN_PASSWORD}' 2>/dev/null | base64 -d || echo "")

        if [[ -n "$idc_instance_id" && -n "$domain_name" && "$domain_name" != "None" && -n "$keycloak_admin_password" ]]; then
            echo "Running IDC-Keycloak federation setup..." >&2
            # The password goes through the environment, not the command line (visible in ps).
            KC_ADMIN_PASSWORD="$keycloak_admin_password" python3 "$script_dir/configure_identity_center.py" \
                --region "$idc_region" \
                --workshop-region "$workshop_region" \
                --instance-id "$idc_instance_id" \
                --keycloak-dns "$domain_name" 2>&1 | tail -5 >&2

            echo "Retrying token retrieval..." >&2
            token=$(python3 "$script_dir/argocd_token_automation.py" \
                --url "$server_url" \
                --username "user1" \
                --password "${IDE_PASSWORD}" \
                --output token 2>/tmp/argocd-token-debug.log)
        else
            echo "ERROR: Cannot configure IDC federation (missing: instance_id=$idc_instance_id, domain=$domain_name, kc_password=$([ -n "$keycloak_admin_password" ] && echo set || echo missing))" >&2
        fi
    fi

    if [[ -z "$token" || "$token" == "Failed to retrieve token" ]]; then
        echo "ERROR: Failed to retrieve ArgoCD token. Debug log:" >&2
        cat /tmp/argocd-token-debug.log >&2
        return 1
    fi

    export ARGOCD_AUTH_TOKEN="$token"
    export ARGOCD_SERVER=$(echo "$server_url" | sed 's|https://||;s|/.*||')
    export ARGOCD_OPTS="--grpc-web"

    # Persist to platform.sh so new shells pick up the refreshed token
    local platform_sh="$HOME/.bashrc.d/platform.sh"
    if [[ -f "$platform_sh" ]]; then
        if grep -q "^export ARGOCD_AUTH_TOKEN=" "$platform_sh"; then
            sed -i "s|^export ARGOCD_AUTH_TOKEN=.*|export ARGOCD_AUTH_TOKEN=\"$token\"|" "$platform_sh"
        else
            echo "export ARGOCD_AUTH_TOKEN=\"$token\"" >> "$platform_sh"
        fi
        if grep -q "^export ARGOCD_SERVER=" "$platform_sh"; then
            sed -i "s|^export ARGOCD_SERVER=.*|export ARGOCD_SERVER=\"$ARGOCD_SERVER\"|" "$platform_sh"
        else
            echo "export ARGOCD_SERVER=\"$ARGOCD_SERVER\"" >> "$platform_sh"
        fi
        if grep -q "^export ARGOCD_OPTS=" "$platform_sh"; then
            sed -i "s|^export ARGOCD_OPTS=.*|export ARGOCD_OPTS=\"--grpc-web\"|" "$platform_sh"
        else
            echo "export ARGOCD_OPTS=\"--grpc-web\"" >> "$platform_sh"
        fi
    fi

    echo "ArgoCD token refreshed. Server: $ARGOCD_SERVER"

    # Also update the argocd CLI config file so 'argocd app sync' etc. work
    # without requiring env vars. The CLI prefers its config file over env vars
    # when a server entry exists — leaving a stale token there causes
    # "Unauthenticated: invalid session" even when ARGOCD_AUTH_TOKEN is correct.
    argocd login "$ARGOCD_SERVER" \
        --auth-token "$token" \
        --grpc-web \
        --skip-test-tls \
        </dev/null \
        >/dev/null 2>&1 || true
}
