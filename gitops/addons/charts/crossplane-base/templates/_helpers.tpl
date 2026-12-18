{{/*
  "true" when the provider or function in .item is rendered on this cluster, "" otherwise.
  Rendered only when it has a version AND is not switched off:
    enabled       false switches it off everywhere (absent = on).
    spokeEnabled  overrides `enabled` on spokes only (clusterRole: spoke). Absent = follows `enabled`.
  clusterRole is "hub" unless the registry sets it from the cluster secret's fleet_member label.
  Compared as strings so a templated "false" is honoured, not read as a non-empty (true) string.
*/}}
{{- define "crossplane-base.on" -}}
{{- $p := .item -}}
{{- $on := "true" -}}
{{- if hasKey $p "enabled" }}{{- $on = toString $p.enabled -}}{{- end -}}
{{- if and (eq (toString (.root.Values.clusterRole | default "hub")) "spoke") (hasKey $p "spokeEnabled") }}{{- $on = toString $p.spokeEnabled -}}{{- end -}}
{{- if and $p.version (ne $on "false") }}true{{- end -}}
{{- end -}}
