{{/* Chart name, overridable. */}}
{{- define "vastai-operator.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully qualified app name. */}}
{{- define "vastai-operator.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "vastai-operator.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Common labels. */}}
{{- define "vastai-operator.labels" -}}
helm.sh/chart: {{ include "vastai-operator.chart" . }}
{{ include "vastai-operator.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selector labels — must match the raw deployment.yaml selector. */}}
{{- define "vastai-operator.selectorLabels" -}}
app.kubernetes.io/name: vastai-operator
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* What the operator and the tunnel process both know about public routes. */}}
{{- define "vastai-operator.cloudflare" -}}
{{- $c := .Values.cloudflare -}}
{{- dict "accountId" $c.accountId "zoneId" $c.zoneId "zone" $c.zone "roles" $c.roles | toJson -}}
{{- end -}}

{{/* ServiceAccount name. */}}
{{- define "vastai-operator.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "vastai-operator.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}
