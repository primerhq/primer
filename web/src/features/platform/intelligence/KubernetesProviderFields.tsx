import { useId } from "react";
import { FormField, Input, Select, Switch, Textarea } from "@/components/ui";
import { SecretRefInput } from "../shared/SecretRefInput";

// The workspace kind that runs pods in a Kubernetes cluster: its form is
// written by hand (nested connection and reachability objects), not built
// from _types. Everything Kubernetes lives here; ProviderForm only picks
// the kind and calls into this module.

export const KUBERNETES_KIND = "kubernetes";

// The hand-built state of the Kubernetes form: one flat object the body
// builder turns back into the nested config the server expects.
export interface K8sState {
  variant: "system" | "agent_sandbox";
  connection: "in_cluster" | "kubeconfig" | "service_account_token";
  kubeconfigPath: string;
  kubeconfigContext: string;
  apiserverUrl: string;
  caData: string;
  token: string;
  tokenNamespace: string;
  namespace: string;
  reachability: "in_cluster" | "ingress" | "gateway_httproute" | "port_forward";
  kubectl: string;
  ingressUrlTemplate: string;
  imagePullSecrets: string;
  defaultDenyEgress: boolean;
}

// A new provider defaults to a kubeconfig connection: most operators run
// primer outside the cluster, and port-forward reachability needs one.
export const K8S_DEFAULTS: K8sState = {
  variant: "system",
  connection: "kubeconfig",
  kubeconfigPath: "",
  kubeconfigContext: "",
  apiserverUrl: "",
  caData: "",
  token: "",
  tokenNamespace: "",
  namespace: "",
  reachability: "in_cluster",
  kubectl: "kubectl",
  ingressUrlTemplate: "",
  imagePullSecrets: "",
  defaultDenyEgress: false,
};

const str = (value: unknown): string =>
  typeof value === "string" ? value : "";

// Read a stored Kubernetes config into the flat form state.
export function hydrateK8s(config: Record<string, unknown>): K8sState {
  const s: K8sState = { ...K8S_DEFAULTS };
  if (config.variant === "agent_sandbox") s.variant = "agent_sandbox";
  const conn = config.connection;
  if (conn != null && typeof conn === "object") {
    const c = conn as Record<string, unknown>;
    if (c.kind === "kubeconfig") {
      s.connection = "kubeconfig";
      s.kubeconfigPath = str(c.path);
      s.kubeconfigContext = str(c.context);
    } else if (c.kind === "service_account_token") {
      s.connection = "service_account_token";
      s.apiserverUrl = str(c.apiserver_url);
      s.caData = str(c.ca_data);
      s.token = str(c.token);
      s.tokenNamespace = str(c.namespace);
    } else {
      s.connection = "in_cluster";
    }
  }
  s.namespace = str(config.namespace);
  const reach = config.reachability;
  if (reach != null && typeof reach === "object") {
    const r = reach as Record<string, unknown>;
    if (r.kind === "ingress") {
      s.reachability = "ingress";
      s.ingressUrlTemplate = str(r.url_template);
    } else if (r.kind === "port_forward") {
      s.reachability = "port_forward";
      s.kubectl = str(r.kubectl) || "kubectl";
    } else if (r.kind === "gateway_httproute") {
      s.reachability = "gateway_httproute";
    } else {
      s.reachability = "in_cluster";
    }
  }
  if (Array.isArray(config.image_pull_secrets)) {
    s.imagePullSecrets = config.image_pull_secrets
      .map((name) => str(name))
      .filter(Boolean)
      .join(", ");
  }
  s.defaultDenyEgress = config.default_deny_egress === true;
  return s;
}

// The top-level config keys the typed fields own. Everything else belongs
// in the Advanced options pane, which is the pane's to keep: a key the
// person adds there rides back, a key they delete there is really gone.
const TYPED_KEYS: Record<string, true> = {
  kind: true,
  variant: true,
  connection: true,
  namespace: true,
  image_pull_secrets: true,
  default_deny_egress: true,
};

// The pane's seed from a stored row: every key the typed fields do not
// own. A gateway reachability has no typed fields beyond its kind, so its
// routing object is one of these keys; every other reachability kind is
// built from the typed fields and stays out of the pane.
export function k8sAdvanced(config: Record<string, unknown>): string {
  const reach = config.reachability;
  const reachKind =
    reach != null && typeof reach === "object"
      ? str((reach as Record<string, unknown>).kind)
      : "";
  const known: Record<string, true> = { ...TYPED_KEYS };
  if (reachKind !== "gateway_httproute") known.reachability = true;
  const extra: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(config)) {
    if (known[key] === undefined) extra[key] = value;
  }
  return Object.keys(extra).length > 0 ? JSON.stringify(extra, null, 2) : "";
}

// The pane's text as a JSON object: null when it is not one (blank counts
// as an empty object). The pane is the source of truth for the keys the
// typed fields do not own, so it must be valid before a save goes out.
export function k8sPaneObject(
  configJson: string,
): Record<string, unknown> | null {
  if (configJson.trim() === "") return {};
  try {
    const parsed: unknown = JSON.parse(configJson);
    if (
      parsed != null &&
      typeof parsed === "object" &&
      !Array.isArray(parsed)
    ) {
      return parsed as Record<string, unknown>;
    }
    return null;
  } catch {
    return null;
  }
}

// What to say at the Advanced options pane, for every provider kind.
export function paneError(configJson: string): string | null {
  return k8sPaneObject(configJson) === null
    ? "Enter a JSON object, or leave the pane empty."
    : null;
}

// The two save-blocking errors a Kubernetes form can carry, derived from
// the current state so they appear and clear with it:
// - the pane holds text that is not a JSON object;
// - port_forward is chosen while the connection is not a kubeconfig (the
//   server would refuse it later; kubectl would need the token in a file
//   or an argument), or a gateway reachability is chosen with no routing
//   object in the pane to say where to set it.
export function k8sErrors(
  k8s: K8sState,
  configJson: string,
): { pane: string | null; reachability: string | null } {
  const pane = k8sPaneObject(configJson);
  if (pane === null) {
    return { pane: paneError(configJson), reachability: null };
  }
  if (k8s.reachability === "port_forward" && k8s.connection !== "kubeconfig") {
    return {
      pane: null,
      reachability:
        "port_forward reachability needs a kubeconfig connection: with an in-cluster or service-account-token connection kubectl would need the token in a file or an argument.",
    };
  }
  if (
    k8s.reachability === "gateway_httproute" &&
    (pane.reachability == null ||
      typeof pane.reachability !== "object" ||
      Array.isArray(pane.reachability))
  ) {
    return {
      pane: null,
      reachability:
        "Gateway reachability has no routing object: set it in the Advanced options (JSON) pane below.",
    };
  }
  return { pane: null, reachability: null };
}

// The body the form sends for a Kubernetes provider. The config comes from the
// pane and the typed fields: the typed fields win their keys, the pane keeps
// every other key it holds, and a key the person deleted from the pane is
// really gone. Callers block the save before reaching here when k8sErrors says
// the form is not saveable.
export function k8sBody(
  id: string,
  k8s: K8sState,
  configJson: string,
): Record<string, unknown> {
  const pane = k8sPaneObject(configJson) ?? {};
  const connection: Record<string, unknown> =
    k8s.connection === "kubeconfig"
      ? {
          kind: "kubeconfig",
          path: k8s.kubeconfigPath.trim(),
          context: k8s.kubeconfigContext.trim() || null,
        }
      : k8s.connection === "service_account_token"
        ? {
            kind: "service_account_token",
            apiserver_url: k8s.apiserverUrl.trim(),
            ca_data: k8s.caData,
            token: k8s.token,
            namespace: k8s.tokenNamespace.trim() || "default",
          }
        : { kind: "in_cluster" };
  let reachability: Record<string, unknown>;
  if (k8s.reachability === "port_forward") {
    reachability = {
      kind: "port_forward",
      kubectl: k8s.kubectl.trim() || "kubectl",
    };
  } else if (k8s.reachability === "ingress") {
    reachability = {
      kind: "ingress",
      url_template: k8s.ingressUrlTemplate.trim(),
    };
  } else if (k8s.reachability === "gateway_httproute") {
    // The pane carries the gateway's routing object; the typed field owns
    // only the kind. k8sErrors blocks the save when the pane holds none.
    const kept =
      pane.reachability != null && typeof pane.reachability === "object"
        ? (pane.reachability as Record<string, unknown>)
        : {};
    reachability = { ...kept, kind: "gateway_httproute" };
  } else {
    reachability = { kind: "in_cluster" };
  }
  const config: Record<string, unknown> = {
    ...pane,
    kind: KUBERNETES_KIND,
    variant: k8s.variant,
    connection,
    namespace: k8s.namespace.trim(),
    reachability,
    image_pull_secrets: k8s.imagePullSecrets
      .split(",")
      .map((name) => name.trim())
      .filter(Boolean),
    default_deny_egress: k8s.defaultDenyEgress,
  };
  return {
    ...(id !== "" ? { id } : {}),
    provider: KUBERNETES_KIND,
    config,
  };
}

// The Kubernetes fields, rendered inside the form's Connection &
// Configuration section. `errors.reachability` is the Reachability
// field's inline error (port_forward without a kubeconfig connection, or
// a gateway reachability with no routing object in the pane).
export function KubernetesProviderFields({
  k8s,
  setField,
  reachabilityError,
}: {
  k8s: K8sState;
  setField: <K extends keyof K8sState>(key: K, value: K8sState[K]) => void;
  reachabilityError: string | null;
}) {
  const egressHelpId = useId();
  return (
    <>
      <FormField
        label="Connection"
        required
        help="How the platform authenticates to the kube apiserver."
      >
        <Select
          options={[
            { value: "kubeconfig", label: "kubeconfig" },
            { value: "in_cluster", label: "in_cluster" },
            {
              value: "service_account_token",
              label: "service_account_token",
            },
          ]}
          value={k8s.connection}
          onValueChange={(v) =>
            setField("connection", v as K8sState["connection"])
          }
          aria-label="Connection"
        />
      </FormField>
      {k8s.connection === "kubeconfig" ? (
        <>
          <FormField
            label="Kubeconfig path"
            required
            help="A path on the computer primer runs on. ~ is that user's home folder."
          >
            <Input
              aria-label="Kubeconfig path"
              value={k8s.kubeconfigPath}
              onChange={(e) => setField("kubeconfigPath", e.target.value)}
            />
          </FormField>
          <FormField
            label="Kubeconfig context"
            help="Blank uses the file's current-context."
          >
            <Input
              aria-label="Kubeconfig context"
              value={k8s.kubeconfigContext}
              onChange={(e) => setField("kubeconfigContext", e.target.value)}
            />
          </FormField>
        </>
      ) : null}
      {k8s.connection === "service_account_token" ? (
        <>
          <FormField
            label="Apiserver URL"
            required
            help="https://<host>:<port> address of the apiserver."
          >
            <Input
              aria-label="Apiserver URL"
              value={k8s.apiserverUrl}
              onChange={(e) => setField("apiserverUrl", e.target.value)}
            />
          </FormField>
          <FormField
            label="CA data"
            required
            help="PEM cluster CA certificate."
          >
            <Textarea
              rows={3}
              aria-label="CA data"
              value={k8s.caData}
              onChange={(e) => setField("caData", e.target.value)}
            />
          </FormField>
          <FormField
            label="Token"
            required
            help="Bearer token for the service account; may be a $&#123;secret:NAME&#125; reference."
          >
            <SecretRefInput
              aria-label="Token"
              value={k8s.token}
              onChange={(v) => setField("token", v)}
            />
          </FormField>
          <FormField
            label="Token namespace"
            help="Informational: the namespace the token claims."
          >
            <Input
              aria-label="Token namespace"
              value={k8s.tokenNamespace}
              onChange={(e) => setField("tokenNamespace", e.target.value)}
            />
          </FormField>
        </>
      ) : null}
      <FormField label="Namespace" required>
        <Input
          aria-label="Namespace"
          value={k8s.namespace}
          onChange={(e) => setField("namespace", e.target.value)}
        />
      </FormField>
      <FormField
        label="Reachability"
        required
        help="How the platform reaches primer-runtime inside each workspace pod."
        error={reachabilityError ?? undefined}
      >
        <Select
          options={[
            { value: "in_cluster", label: "in_cluster" },
            { value: "ingress", label: "ingress" },
            {
              value: "gateway_httproute",
              label: "gateway_httproute",
              hint: "Routing is set in Advanced options (JSON).",
            },
            {
              value: "port_forward",
              label: "port_forward",
              hint:
                k8s.connection === "kubeconfig"
                  ? "kubectl must be installed where primer runs"
                  : "Needs a kubeconfig connection: with an in-cluster or service-account-token connection kubectl would need the token in a file or an argument.",
              disabled: k8s.connection !== "kubeconfig",
            },
          ]}
          value={k8s.reachability}
          onValueChange={(v) =>
            setField("reachability", v as K8sState["reachability"])
          }
          aria-label="Reachability"
        />
      </FormField>
      {k8s.reachability === "port_forward" ? (
        <FormField
          label="kubectl"
          help="The kubectl executable primer runs: a name on PATH or a path."
        >
          <Input
            aria-label="kubectl"
            value={k8s.kubectl}
            onChange={(e) => setField("kubectl", e.target.value)}
          />
        </FormField>
      ) : null}
      {k8s.reachability === "ingress" ? (
        <FormField
          label="Ingress URL template"
          required
          help="wss:// template with {workspace_id}."
        >
          <Input
            aria-label="Ingress URL template"
            value={k8s.ingressUrlTemplate}
            onChange={(e) => setField("ingressUrlTemplate", e.target.value)}
          />
        </FormField>
      ) : null}
      {k8s.reachability === "gateway_httproute" ? (
        <p className="text-[12px] text-text-muted">
          Gateway routing (the Gateway reference and its routing strategy) is
          set in Advanced options (JSON) below.
        </p>
      ) : null}
      <FormField
        label="Variant"
        help="How the cluster materialises each workspace."
      >
        <Select
          options={[
            { value: "system", label: "system" },
            // Not implemented: every workspace create on it answers 501. A
            // row that already holds it keeps it.
            {
              value: "agent_sandbox",
              label: "agent_sandbox",
              hint: "Not built yet.",
              disabled: k8s.variant !== "agent_sandbox",
            },
          ]}
          value={k8s.variant}
          onValueChange={(v) => setField("variant", v as K8sState["variant"])}
          aria-label="Variant"
        />
      </FormField>
      <FormField
        label="Image pull secrets"
        help="Pre-created imagePullSecrets in the namespace, comma-separated."
      >
        <Input
          aria-label="Image pull secrets"
          value={k8s.imagePullSecrets}
          onChange={(e) => setField("imagePullSecrets", e.target.value)}
        />
      </FormField>
      <div className="flex flex-col gap-1">
        <div className="flex items-center gap-2">
          <Switch
            checked={k8s.defaultDenyEgress}
            onCheckedChange={(checked) =>
              setField("defaultDenyEgress", checked)
            }
            aria-label="Default deny egress"
            aria-describedby={egressHelpId}
          />
          <span className="text-[13px] text-text">Default deny egress</span>
        </div>
        <p id={egressHelpId} className="text-[12px] text-text-muted">
          Cuts the workspace pods off from everything outbound, DNS included,
          until rules allow it.
        </p>
      </div>
    </>
  );
}
