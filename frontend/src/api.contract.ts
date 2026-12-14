/**
 * Compile-time checks that the dashboard aliases remain tied to the generated
 * method/path contracts. This module has no runtime imports or emitted values.
 */
import type { components, operations } from "./generated/api-schema";
import type {
  BaselineResponse,
  BaselineSetRequest,
  Finding,
  FindingStatus,
  FindingParams,
  Gate,
  GateMutationResponse,
  GateResult,
  GateRule,
  GateRuleResult,
  GateUpsertRequest,
  OverviewResponse,
  OverviewScan,
  PageParams,
  PackSummary,
  PackValidation,
  PolicyConfiguration,
  PolicyExceptions,
  PolicyInfo,
  PolicyOwnership,
  PolicyScope,
  PolicyMutationResponse,
  PolicyUpsertRequest,
  PolicyEnforcement,
  RemediationAction,
  RemediationNode,
  RemediationPayload,
  RemediationTarget,
  Repository,
  RepositoryTrendsResponse,
  ReportFinding,
  ReportFindingEvidence,
  ReportFindingLocation,
  ReportIssue,
  ScanReport,
  ScanStatus,
  ScanSummary,
  ScanTransitionResponse,
  Severity,
  Suppression,
  SuppressionInput,
  SuppressionUpdateInput,
  TrendPoint,
} from "./api";
import type {
  cancelScan,
  createSuppression,
  deleteGate,
  deletePolicy,
  findings,
  getOverview,
  getRepositoryTrends,
  getScanReport,
  getScanStatus,
  listPackGates,
  listPackPolicies,
  listPacks,
  listRepositories,
  listSuppressions,
  scanHistory,
  setBaseline,
  triggerScan,
  updateSuppression,
  upsertGate,
  upsertPolicy,
  validatePack,
} from "./api";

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

type PolicyUpsertOperation =
  operations["_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put"];

type IsAssignable<From, To> = [From] extends [To] ? true : false;
type IsEqual<Left, Right> =
  (<Value>() => Value extends Left ? 1 : 2) extends
  (<Value>() => Value extends Right ? 1 : 2)
    ? (<Value>() => Value extends Right ? 1 : 2) extends
      (<Value>() => Value extends Left ? 1 : 2)
      ? true
      : false
    : false;
type Assert<Condition extends true> = Condition;
type AssertFalse<Condition extends false> = Condition;
type Items<Value> = Value extends readonly (infer Item)[] ? Item : never;
type WithoutNull<Value> = {
  [Key in keyof Value]: Exclude<Value[Key], null>;
};

export type ApiWrapperResponseContracts = [
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof getOverview>>,
      JsonResponse<operations["overview_api_v1_overview_get"]>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof getRepositoryTrends>>,
      JsonResponse<operations["repository_trends_api_v1_repos__repository_id__trends_get"]>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof listRepositories>>>,
      Items<JsonResponse<operations["list_repositories_api_v1_repos_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof triggerScan>>,
      JsonResponse<operations["trigger_scan_api_v1_repos__repository_id__scans_post"]>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof cancelScan>>,
      JsonResponse<operations["cancel_scan_api_v1_scans__scan_id__cancel_post"]>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof getScanStatus>>,
      JsonResponse<operations["scan_status_api_v1_scans__scan_id__get"]>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof scanHistory>>["items"]>,
      Items<JsonResponse<operations["scan_history_api_v1_repos__repository_id__scans_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof setBaseline>>,
      JsonResponse<operations["set_baseline_api_v1_repos__repository_id__baseline_put"]>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof getScanReport>>,
      JsonResponse<operations["scan_report_api_v1_scans__scan_id__report_get"]>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof findings>>["items"]>,
      Items<JsonResponse<operations["scan_findings_api_v1_scans__scan_id__findings_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof listSuppressions>>>,
      Items<JsonResponse<operations["list_suppressions_api_v1_suppressions_get"]>>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof createSuppression>>,
      JsonResponse<operations["create_suppression_api_v1_suppressions_post"]>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof updateSuppression>>,
      JsonResponse<operations["update_suppression_api_v1_suppressions__suppression_id__patch"]>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof listPacks>>>,
      Items<JsonResponse<operations["_pack_list_api_v1_packs_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof listPackPolicies>>>,
      Items<JsonResponse<operations["_pack_policies_api_v1_packs__pack_name__policies_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof upsertPolicy>>,
      JsonResponse<operations["_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put"]>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof upsertPolicy>>,
      JsonResponse<operations["_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put"]>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof deletePolicy>>,
      JsonResponse<operations["_pack_delete_policy_api_v1_packs__pack_name__policies__policy_id__delete"]>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof validatePack>>,
      JsonResponse<operations["_pack_validate_api_v1_packs__pack_name__validate_post"]>
    >
  >,
  Assert<
    IsAssignable<
      Items<Awaited<ReturnType<typeof listPackGates>>>,
      Items<JsonResponse<operations["_pack_gates_api_v1_packs__pack_name__gates_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Awaited<ReturnType<typeof upsertGate>>,
      JsonResponse<operations["_pack_upsert_gate_api_v1_packs__pack_name__gates__gate_id__put"]>
    >
  >,
  Assert<
    IsEqual<
      Awaited<ReturnType<typeof deleteGate>>,
      JsonResponse<operations["_pack_delete_gate_api_v1_packs__pack_name__gates__gate_id__delete"]>
    >
  >,
];

export type ApiWrapperRequestContracts = [
  Assert<
    IsEqual<
      PolicyUpsertRequest,
      JsonRequest<operations["_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put"]>
    >
  >,
  Assert<
    IsEqual<
      GateUpsertRequest,
      JsonRequest<operations["_pack_upsert_gate_api_v1_packs__pack_name__gates__gate_id__put"]>
    >
  >,
  Assert<
    IsEqual<SuppressionInput, JsonRequest<operations["create_suppression_api_v1_suppressions_post"]>>
  >,
  Assert<
    IsEqual<
      SuppressionUpdateInput,
      JsonRequest<operations["update_suppression_api_v1_suppressions__suppression_id__patch"]>
    >
  >,
  Assert<
    IsEqual<
      BaselineSetRequest,
      JsonRequest<operations["set_baseline_api_v1_repos__repository_id__baseline_put"]>
    >
  >,
  Assert<
    IsEqual<
      PageParams,
      Pick<NonNullable<operations["scan_history_api_v1_repos__repository_id__scans_get"]["parameters"]["query"]>, "limit" | "offset">
    >
  >,
  Assert<
    IsAssignable<
      FindingParams,
      WithoutNull<NonNullable<operations["scan_findings_api_v1_scans__scan_id__findings_get"]["parameters"]["query"]>>
    >
  >,
  Assert<IsEqual<FindingParams["baseline_status"], "existing" | "new" | undefined>>,
  Assert<
    IsEqual<
      Parameters<typeof upsertPolicy>[0],
      PolicyUpsertOperation["parameters"]["path"]["pack_name"]
    >
  >,
  Assert<
    IsEqual<
      Parameters<typeof upsertPolicy>[1],
      PolicyUpsertOperation["parameters"]["path"]["policy_id"]
    >
  >,
  Assert<IsEqual<Parameters<typeof upsertPolicy>[2], PolicyUpsertRequest>>,
  Assert<IsEqual<BaselineResponse, components["schemas"]["BaselineResponse"]>>,
  Assert<IsEqual<Repository, components["schemas"]["RepositoryResponse"]>>,
  Assert<IsEqual<ScanSummary, components["schemas"]["ScanSummaryResponse"]>>,
  Assert<IsEqual<ScanStatus, components["schemas"]["ScanStatusResponse"]>>,
  Assert<IsEqual<ScanTransitionResponse, components["schemas"]["ScanTransitionResponse"]>>,
  Assert<IsEqual<OverviewResponse, components["schemas"]["OverviewResponse"]>>,
  Assert<IsEqual<RepositoryTrendsResponse, components["schemas"]["RepositoryTrendsResponse"]>>,
  Assert<IsEqual<PackSummary, components["schemas"]["PackSummaryResponse"]>>,
  Assert<IsEqual<PolicyMutationResponse, components["schemas"]["PolicyMutationResponse"]>>,
  Assert<IsEqual<GateMutationResponse, components["schemas"]["GateMutationResponse"]>>,
  Assert<IsEqual<PackValidation, components["schemas"]["PackValidationResponse"]>>,
  Assert<IsEqual<OverviewScan, components["schemas"]["OverviewScan"]>>,
  Assert<IsEqual<TrendPoint, components["schemas"]["TrendPoint"]>>,
  Assert<
    IsEqual<
      Suppression,
      Items<JsonResponse<operations["list_suppressions_api_v1_suppressions_get"]>>
    >
  >,
  Assert<
    IsEqual<
      Gate,
      Items<JsonResponse<operations["_pack_gates_api_v1_packs__pack_name__gates_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      Finding,
      Items<JsonResponse<operations["scan_findings_api_v1_scans__scan_id__findings_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      PolicyInfo,
      Items<JsonResponse<operations["_pack_policies_api_v1_packs__pack_name__policies_get"]>>
    >
  >,
  Assert<
    IsAssignable<
      ScanReport,
      JsonResponse<operations["scan_report_api_v1_scans__scan_id__report_get"]>
    >
  >,
  AssertFalse<IsAssignable<GateUpsertRequest, Gate>>,
  AssertFalse<"id" extends keyof GateUpsertRequest ? true : false>,
];

type GateInputRule = GateUpsertRequest["rules"][number];
export type GateRequestContracts = [
  Assert<IsEqual<GateRule["type"], GateInputRule["type"]>>,
  AssertFalse<undefined extends GateInputRule["type"] ? true : false>,
  Assert<IsAssignable<{ type: "no-new-findings" }, GateInputRule>>,
  Assert<IsAssignable<{ type: "max-severity"; severity: "critical" }, GateInputRule>>,
  Assert<IsAssignable<{ type: "max-findings"; count: 4 }, GateInputRule>>,
  Assert<IsAssignable<{ type: "always-block"; policy_ids: ["OWN-001"] }, GateInputRule>>,
  Assert<IsAssignable<{ type: "failure-rate"; max_percent: 15 }, GateInputRule>>,
  AssertFalse<IsAssignable<{ severity: "high" }, GateInputRule>>,
  AssertFalse<IsAssignable<{ type: "max-severity"; severity: "blocker" }, GateInputRule>>,
  AssertFalse<IsAssignable<{ type: "new-rule" }, GateInputRule>>,
];

export type PolicyRequestResponseContracts = [
  Assert<IsAssignable<{}, Pick<PolicyUpsertRequest, "tags" | "configuration" | "ownership" | "scope" | "exceptions" | "enforcement" | "safe_path" | "source_version">>>,
  Assert<IsEqual<PolicyUpsertRequest["tags"], string[] | null | undefined>>,
  Assert<IsEqual<PolicyUpsertRequest["configuration"], Record<string, unknown> | null | undefined>>,
  Assert<IsAssignable<null, PolicyUpsertRequest["configuration"]>>,
  Assert<IsAssignable<{ kind: "custom-policy-kind"; arbitrary: { accepted: true } }, NonNullable<PolicyUpsertRequest["configuration"]>>>,
  AssertFalse<IsAssignable<{ kind: "custom-policy-kind" }, PolicyConfiguration>>,
  Assert<IsEqual<PolicyUpsertRequest["check_kind"], string | null | undefined>>,
  Assert<IsEqual<PolicyUpsertRequest["check_config"], Record<string, unknown> | null | undefined>>,
  Assert<IsAssignable<"CUSTOM_STATUS", PolicyUpsertRequest["status"]>>,
  AssertFalse<IsAssignable<"CUSTOM_STATUS", PolicyInfo["status"]>>,
  Assert<IsAssignable<"CUSTOM_SEVERITY", PolicyUpsertRequest["severity"]>>,
  AssertFalse<IsAssignable<"CUSTOM_SEVERITY", PolicyInfo["severity"]>>,
  Assert<IsEqual<PolicyInfo["check_kind"], string>>,
  Assert<IsEqual<PolicyInfo["check_config"], PolicyConfiguration>>,
  Assert<
    IsEqual<
      PolicyConfiguration["kind"],
      | "required-owner"
      | "required-tags"
      | "execution-timeout"
      | "retry-bounds"
      | "top-level-io"
      | "forbidden-operators"
      | "idempotence"
      | "orchestration-boundary"
      | "sensitive-logging"
      | "approved-abstractions"
      | "start-date-freshness"
      | "catchup-policy"
      | "module-scope-variables"
      | "dynamic-dag-factory"
      | "ruff-air"
    >
  >,
  Assert<IsEqual<PolicyOwnership["approvers"], string[]>>,
  Assert<IsEqual<PolicyScope["files"], string[]>>,
  Assert<IsEqual<PolicyExceptions["require_reason"], boolean>>,
  Assert<
    IsEqual<
      PolicyEnforcement["type"],
      components["schemas"]["EnforcementType"]
    >
  >,
];

export type DerivedEnumContracts = [
  Assert<
    IsEqual<
      FindingStatus,
      "PASS" | "FAIL" | "NEEDS_REVIEW" | "NOT_APPLICABLE" | "SKIPPED" | "ERROR"
    >
  >,
  Assert<
    IsEqual<Severity, "info" | "low" | "medium" | "high" | "critical">
  >,
  Assert<
    IsEqual<
      RemediationAction,
      "add-kwarg" | "set-kwarg" | "add-owner" | "add-tags" | "move-statement" | "manual"
    >
  >,
  Assert<IsEqual<RemediationNode, "dag-call" | "task-call" | "statement">>,
];

export type ReportWireContracts = [
  Assert<IsEqual<ScanReport["report_version"], "1" | "2">>,
  Assert<IsAssignable<null, ScanReport["gate_result"]>>,
  AssertFalse<undefined extends ScanReport["findings"] ? true : false>,
  AssertFalse<undefined extends ScanReport["issues"] ? true : false>,
  AssertFalse<undefined extends ReportFinding["location"] ? true : false>,
  Assert<IsAssignable<null, ReportFinding["evidence"]>>,
  Assert<IsAssignable<null, ReportFindingLocation["file"]>>,
  Assert<IsAssignable<null, ReportFindingEvidence["code_hash"]>>,
  Assert<IsAssignable<null, ReportIssue["path"]>>,
  Assert<IsEqual<ReportIssue["fatal"], boolean>>,
  Assert<IsEqual<GateResult["rules"][number], GateRuleResult>>,
  Assert<IsEqual<GateRuleResult["matching_findings"], number>>,
  AssertFalse<undefined extends RemediationPayload["target"] ? true : false>,
  Assert<IsEqual<RemediationPayload["target"], RemediationTarget | null>>,
  AssertFalse<undefined extends RemediationTarget["node"] ? true : false>,
];
