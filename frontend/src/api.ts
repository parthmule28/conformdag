/**
 * Typed client for the stable /api/v1 platform contract.
 *
 * The transport is hand-written for the dashboard; wire aliases derive from
 * the generated OpenAPI schema. Components never construct endpoint URLs or
 * parse transport details — `request()` and `requestPage()` own that boundary.
 */
import type { components, operations } from "./generated/api-schema";

const BASE = "/api/v1";
const TOKEN_KEY = "conformdag-admin-token";

type JsonResponse<
  Operation extends {
    responses: { 200: { content: { "application/json": unknown } } };
  },
> = Operation["responses"][200]["content"]["application/json"];

type JsonRequest<
  Operation extends {
    requestBody: { content: { "application/json": unknown } };
  },
> = Operation["requestBody"]["content"]["application/json"];

type QueryParameters<
  Operation extends {
    parameters: { query?: unknown };
  },
> = NonNullable<Operation["parameters"]["query"]>;

type PathParameters<
  Operation extends {
    parameters: { path?: unknown };
  },
> = NonNullable<Operation["parameters"]["path"]>;

type ArrayItem<Value> = Value extends readonly (infer Item)[] ? Item : never;
type Replace<T, Replacements extends object> = Omit<T, keyof Replacements> & Replacements;

/**
 * Pydantic model_dump() includes model defaults in stored/response JSON. OpenAPI
 * correctly keeps these optional for input validation, so only response aliases
 * with verified serialized defaults use this narrow projection. The key lists
 * below match model defaults in models/policy.py, models/report.py,
 * models/findings.py, and models/gates.py; policy responses use
 * _policy_response(), and reports are revalidated by load_report() before
 * FastAPI serializes them.
 */
type SerializedDefaults<T, Keys extends keyof T> = Omit<T, Keys> & Required<Pick<T, Keys>>;

type OverviewOperation = operations["overview_api_v1_overview_get"];
type RepositoryTrendsOperation = operations["repository_trends_api_v1_repos__repository_id__trends_get"];
type ListRepositoriesOperation = operations["list_repositories_api_v1_repos_get"];
type TriggerScanOperation = operations["trigger_scan_api_v1_repos__repository_id__scans_post"];
type CancelScanOperation = operations["cancel_scan_api_v1_scans__scan_id__cancel_post"];
type ScanStatusOperation = operations["scan_status_api_v1_scans__scan_id__get"];
type ScanHistoryOperation = operations["scan_history_api_v1_repos__repository_id__scans_get"];
type BaselineOperation = operations["set_baseline_api_v1_repos__repository_id__baseline_put"];
type ExportScanOperation = operations["export_scan_api_v1_scans__scan_id__export__scan_format__get"];
type ScanFindingsOperation = operations["scan_findings_api_v1_scans__scan_id__findings_get"];
type ListSuppressionsOperation = operations["list_suppressions_api_v1_suppressions_get"];
type CreateSuppressionOperation = operations["create_suppression_api_v1_suppressions_post"];
type UpdateSuppressionOperation = operations["update_suppression_api_v1_suppressions__suppression_id__patch"];
type PolicyListOperation = operations["_pack_policies_api_v1_packs__pack_name__policies_get"];
type PolicyUpsertOperation = operations["_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put"];
type PolicyDeleteOperation = operations["_pack_delete_policy_api_v1_packs__pack_name__policies__policy_id__delete"];
type GateListOperation = operations["_pack_gates_api_v1_packs__pack_name__gates_get"];
type GateUpsertOperation = operations["_pack_upsert_gate_api_v1_packs__pack_name__gates__gate_id__put"];
type GateDeleteOperation = operations["_pack_delete_gate_api_v1_packs__pack_name__gates__gate_id__delete"];
type PackValidationOperation = operations["_pack_validate_api_v1_packs__pack_name__validate_post"];
type ScanReportOperation = operations["scan_report_api_v1_scans__scan_id__report_get"];
type WirePolicyInfo = ArrayItem<JsonResponse<PolicyListOperation>>;
type WireScanReport = JsonResponse<ScanReportOperation>;
type WireReportFinding = ArrayItem<NonNullable<WireScanReport["findings"]>>;
type WireGateResult = NonNullable<WireScanReport["gate_result"]>;
type WireGateRuleResult = ArrayItem<WireGateResult["rules"]>;
type WireFinding = ArrayItem<JsonResponse<ScanFindingsOperation>>;
type OverviewQuery = QueryParameters<OverviewOperation>;

export type ScanLifecycleStatus = components["schemas"]["ScanStatus"];
export type FindingStatus = components["schemas"]["FindingStatus"];
export type Severity = components["schemas"]["Severity"];
export type RemediationAction = components["schemas"]["RemediationAction"];
export type RemediationNode = NonNullable<components["schemas"]["RemediationTarget"]["node"]>;
export type RemediationTarget = SerializedDefaults<
  components["schemas"]["RemediationTarget"],
  "column" | "enclosing" | "node"
>;
export type RemediationPayload = Replace<
  SerializedDefaults<components["schemas"]["RemediationPayload"], "hint" | "kwarg" | "value">,
  { target: RemediationTarget | null }
>;

export type Repository = ArrayItem<JsonResponse<ListRepositoriesOperation>>;
export type ScanSummary = ArrayItem<JsonResponse<ScanHistoryOperation>>;
export type Finding = Replace<WireFinding, { fix: RemediationPayload | null }>;
export type Suppression = ArrayItem<JsonResponse<ListSuppressionsOperation>>;
export type SuppressionInput = JsonRequest<CreateSuppressionOperation>;
export type SuppressionUpdateInput = JsonRequest<UpdateSuppressionOperation>;

export type OverviewResponse = JsonResponse<OverviewOperation>;
export type TrendPoint = OverviewResponse["trends"][number];
export type OverviewScan = OverviewResponse["recent_scans"][number];
export type RepositoryTrendsResponse = JsonResponse<RepositoryTrendsOperation>;
export type ScanStatus = JsonResponse<ScanStatusOperation>;
export type GateRuleResult = SerializedDefaults<WireGateRuleResult, "matching_findings">;
export type GateResult = Replace<WireGateResult, { rules: GateRuleResult[] }>;

type WireReportLocation = NonNullable<WireReportFinding["location"]>;
type WireReportEvidence = NonNullable<WireReportFinding["evidence"]>;

export type ReportFindingLocation = SerializedDefaults<
  WireReportLocation,
  "file" | "start_line" | "end_line"
>;
export type ReportFindingEvidence = SerializedDefaults<
  WireReportEvidence,
  "code_hash" | "end_line" | "start_line"
>;
export type ReportFinding = Replace<
  SerializedDefaults<
    WireReportFinding,
    | "audit_evidence"
    | "blocking"
    | "confidence"
    | "evidence"
    | "explanation"
    | "fix"
    | "location"
    | "remediation"
    | "suppressed"
    | "suppression"
  >,
  {
    evidence: ReportFindingEvidence | null;
    fix: RemediationPayload | null;
    location: ReportFindingLocation;
  }
>;
export type ReportIssue = SerializedDefaults<
  ArrayItem<NonNullable<WireScanReport["issues"]>>,
  "fatal" | "path"
>;
export type ScanReport = Replace<
  SerializedDefaults<
    WireScanReport,
    | "files_scanned"
    | "findings"
    | "gate_result"
    | "issues"
    | "policies_evaluated"
    | "policies_skipped"
    | "report_version"
    | "runtime_observations"
  >,
  {
    findings: ReportFinding[];
    gate_result: GateResult | null;
    issues: ReportIssue[];
  }
>;

export type Gate = ArrayItem<JsonResponse<GateListOperation>>;
export type GateRule = Gate["rules"][number];
export type GateUpsertRequest = JsonRequest<
  GateUpsertOperation
>;

export interface Page<T> {
  /** Client transport result: the server JSON body itself remains an array. */
  items: T[];
  total: number;
}

export type PageParams = Pick<
  QueryParameters<ScanHistoryOperation>,
  "limit" | "offset"
>;
type FindingQuery = QueryParameters<ScanFindingsOperation>;
type QueryWithoutNull<Value> = {
  [Key in keyof Value]: Exclude<Value[Key], null>;
};
// OpenAPI describes the query filter as a patterned string. The response
// enumerates the same two values the client exposes for this filter.
export type FindingParams = QueryWithoutNull<FindingQuery> & {
  baseline_status?: NonNullable<Finding["baseline_status"]>;
};

export type ScanTransitionResponse = JsonResponse<
  TriggerScanOperation
>;
export type BaselineResponse = JsonResponse<BaselineOperation>;
export type BaselineSetRequest = JsonRequest<BaselineOperation>;
export type PackSummary = ArrayItem<JsonResponse<operations["_pack_list_api_v1_packs_get"]>>;

export type PolicyOwnership = SerializedDefaults<
  WirePolicyInfo["ownership"],
  "approved_at" | "approvers" | "expires_at" | "review_before"
>;
export type PolicyScope = SerializedDefaults<WirePolicyInfo["scope"], "files" | "operators">;
export type PolicyExceptions = SerializedDefaults<
  WirePolicyInfo["exceptions"],
  "require_expiry" | "require_reason"
>;
export type PolicyEnforcement = SerializedDefaults<
  WirePolicyInfo["enforcement"],
  "allow_abstention" | "blocking" | "deterministic_checks" | "model_check"
>;
export type PolicyConfiguration = WirePolicyInfo["configuration"];
export type PolicyInfo = Replace<
  WirePolicyInfo,
  {
    /** @deprecated Compatibility projection; use configuration.kind. */
    check_kind: WirePolicyInfo["check_kind"];
    /** @deprecated Compatibility projection; use configuration. */
    check_config: WirePolicyInfo["check_config"];
    enforcement: PolicyEnforcement;
    exceptions: PolicyExceptions;
    ownership: PolicyOwnership;
    scope: PolicyScope;
  }
>;
/** The generated request keeps deprecated nullable legacy aliases for compatibility. */
export type PolicyUpsertRequest = JsonRequest<
  PolicyUpsertOperation
>;
export type PolicyMutationResponse = JsonResponse<
  PolicyUpsertOperation
>;
export type GateMutationResponse = JsonResponse<
  GateUpsertOperation
>;
export type PackValidation = JsonResponse<PackValidationOperation>;

export class ApiError extends Error {
  readonly status: number;
  readonly requestId: string | null;
  readonly detail: unknown;

  constructor(status: number, requestId: string | null, detail: unknown, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.requestId = requestId;
    this.detail = detail;
  }
}

export function adminToken(): string | null {
  return window.sessionStorage.getItem(TOKEN_KEY);
}

export function setAdminToken(token: string): void {
  if (token.trim() === "") {
    window.sessionStorage.removeItem(TOKEN_KEY);
    return;
  }
  window.sessionStorage.setItem(TOKEN_KEY, token);
}

function buildHeaders(init?: RequestInit): HeadersInit {
  const token = adminToken();
  return {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...init?.headers,
  };
}

async function parseDetail(response: Response): Promise<unknown> {
  const text = await response.text();
  if (text === "") {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed !== null && typeof parsed === "object" && "detail" in parsed) {
      return (parsed as { detail: unknown }).detail;
    }
    return parsed;
  } catch {
    return text;
  }
}

async function apiError(path: string, response: Response): Promise<ApiError> {
  const requestId = response.headers.get("X-Request-ID");
  const detail = await parseDetail(response);
  return new ApiError(response.status, requestId, detail, `${path} failed with ${response.status}`);
}

type QueryValue = string | number | boolean | undefined;

function queryString(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded === "" ? "" : `?${encoded}`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, { ...init, headers: buildHeaders(init) });
  if (!response.ok) {
    throw await apiError(path, response);
  }
  return (await response.json()) as T;
}

async function requestPage<T>(path: string, init?: RequestInit): Promise<Page<T>> {
  const response = await fetch(`${BASE}${path}`, { ...init, headers: buildHeaders(init) });
  if (!response.ok) {
    throw await apiError(path, response);
  }
  const items = (await response.json()) as T[];
  const total = Number.parseInt(response.headers.get("X-Total-Count") ?? "", 10);
  if (Number.isNaN(total)) {
    throw new ApiError(
      502,
      response.headers.get("X-Request-ID"),
      "response is missing a valid X-Total-Count header",
      `${path} failed with ${response.status}`,
    );
  }
  return { items, total };
}

/* ─── Overview and trends ───────────────────────────────────────── */

export function getOverview(days?: OverviewQuery["days"]): Promise<OverviewResponse> {
  return request<OverviewResponse>(`/overview${queryString({ days })}`);
}

export function getRepositoryTrends(
  repositoryId: PathParameters<RepositoryTrendsOperation>["repository_id"],
  days?: QueryParameters<RepositoryTrendsOperation>["days"],
): Promise<RepositoryTrendsResponse> {
  return request<RepositoryTrendsResponse>(`/repos/${encodeURIComponent(repositoryId)}/trends${queryString({ days })}`);
}

/* ─── Repositories and scans ────────────────────────────────────── */

export function listRepositories(): Promise<Repository[]> {
  return request<Repository[]>("/repos");
}

export function triggerScan(
  repositoryId: PathParameters<TriggerScanOperation>["repository_id"],
): Promise<ScanTransitionResponse> {
  return request<ScanTransitionResponse>(`/repos/${encodeURIComponent(repositoryId)}/scans`, { method: "POST" });
}

export function cancelScan(
  scanId: PathParameters<CancelScanOperation>["scan_id"],
): Promise<JsonResponse<CancelScanOperation>> {
  return request(`/scans/${encodeURIComponent(scanId)}/cancel`, { method: "POST" });
}

export function getScanStatus(
  scanId: PathParameters<ScanStatusOperation>["scan_id"],
): Promise<ScanStatus> {
  return request<ScanStatus>(`/scans/${encodeURIComponent(scanId)}`);
}

export function scanHistory(
  repositoryId: PathParameters<ScanHistoryOperation>["repository_id"],
  params?: PageParams,
): Promise<Page<ScanSummary>> {
  return requestPage<ScanSummary>(
    `/repos/${encodeURIComponent(repositoryId)}/scans${queryString({
      limit: params?.limit,
      offset: params?.offset,
    })}`,
  );
}

export function setBaseline(
  repositoryId: PathParameters<BaselineOperation>["repository_id"],
  scanId: BaselineSetRequest["scan_id"],
): Promise<BaselineResponse> {
  return request<BaselineResponse>(`/repos/${encodeURIComponent(repositoryId)}/baseline`, {
    method: "PUT",
    body: JSON.stringify({ scan_id: scanId } satisfies BaselineSetRequest),
  });
}

export function getScanReport(
  scanId: PathParameters<ScanReportOperation>["scan_id"],
): Promise<ScanReport> {
  return request<ScanReport>(`/scans/${encodeURIComponent(scanId)}/report`);
}

export function findings(
  scanId: PathParameters<ScanFindingsOperation>["scan_id"],
  params?: FindingParams,
): Promise<Page<Finding>> {
  return requestPage<Finding>(
    `/scans/${encodeURIComponent(scanId)}/findings${queryString({
      status: params?.status,
      severity: params?.severity,
      policy_id: params?.policy_id,
      file_path: params?.file_path,
      suppressed: params?.suppressed,
      baseline_status: params?.baseline_status,
      limit: params?.limit,
      offset: params?.offset,
    })}`,
  );
}

export function exportUrl(
  scanId: PathParameters<ExportScanOperation>["scan_id"],
  format: "sarif" | "html" | "json",
): string {
  return `${BASE}/scans/${encodeURIComponent(scanId)}/export/${format}`;
}

/* ─── Suppressions ──────────────────────────────────────────────── */

export function listSuppressions(): Promise<Suppression[]> {
  return request<Suppression[]>("/suppressions");
}

export function createSuppression(payload: SuppressionInput): Promise<JsonResponse<CreateSuppressionOperation>> {
  return request("/suppressions", { method: "POST", body: JSON.stringify(payload) });
}

export function updateSuppression(
  id: PathParameters<UpdateSuppressionOperation>["suppression_id"],
  payload: SuppressionUpdateInput,
): Promise<JsonResponse<UpdateSuppressionOperation>> {
  return request(`/suppressions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

/* ─── Policy packs ──────────────────────────────────────────────── */

export function listPacks(): Promise<PackSummary[]> {
  return request<PackSummary[]>("/packs");
}

export function listPackPolicies(
  packName: PathParameters<PolicyListOperation>["pack_name"],
): Promise<PolicyInfo[]> {
  return request<PolicyInfo[]>(`/packs/${encodeURIComponent(packName)}/policies`);
}

export function upsertPolicy(
  packName: PathParameters<PolicyUpsertOperation>["pack_name"],
  policyId: PathParameters<PolicyUpsertOperation>["policy_id"],
  payload: PolicyUpsertRequest,
): Promise<PolicyMutationResponse> {
  return request<PolicyMutationResponse>(`/packs/${encodeURIComponent(packName)}/policies/${encodeURIComponent(policyId)}`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export function updatePolicy(
  packName: PathParameters<PolicyUpsertOperation>["pack_name"],
  policyId: PathParameters<PolicyUpsertOperation>["policy_id"],
  payload: PolicyUpsertRequest,
): Promise<PolicyMutationResponse> {
  return upsertPolicy(packName, policyId, payload);
}

export function deletePolicy(
  packName: PathParameters<PolicyDeleteOperation>["pack_name"],
  policyId: PathParameters<PolicyDeleteOperation>["policy_id"],
): Promise<JsonResponse<PolicyDeleteOperation>> {
  return request(`/packs/${encodeURIComponent(packName)}/policies/${encodeURIComponent(policyId)}`, {
    method: "DELETE",
  });
}

export function validatePack(
  packName: PathParameters<PackValidationOperation>["pack_name"],
): Promise<PackValidation> {
  return request<PackValidation>(`/packs/${encodeURIComponent(packName)}/validate`, { method: "POST" });
}

/* ─── Quality gates ─────────────────────────────────────────────── */

export function listPackGates(packName: PathParameters<GateListOperation>["pack_name"]): Promise<Gate[]> {
  return request<Gate[]>(`/packs/${encodeURIComponent(packName)}/gates`);
}

export function upsertGate(
  packName: PathParameters<GateUpsertOperation>["pack_name"],
  gateId: PathParameters<GateUpsertOperation>["gate_id"],
  payload: GateUpsertRequest,
): Promise<GateMutationResponse> {
  return request<GateMutationResponse>(`/packs/${encodeURIComponent(packName)}/gates/${encodeURIComponent(gateId)}`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export function deleteGate(
  packName: PathParameters<GateDeleteOperation>["pack_name"],
  gateId: PathParameters<GateDeleteOperation>["gate_id"],
): Promise<JsonResponse<GateDeleteOperation>> {
  return request(`/packs/${encodeURIComponent(packName)}/gates/${encodeURIComponent(gateId)}`, {
    method: "DELETE",
  });
}
