import type { GenerationFailurePayload } from "@/lib/sse";

// Only build_generation_failure in src/ai/story_exceptions.py supplies
// player-facing diagnostics. Transport exceptions can contain provider text.
const playerFacingCodes = new Set([
  "VALIDATION_SERVICE_ERROR", "PERSISTENCE_FAILED", "PROVIDER_TIMEOUT", "EMPTY_OUTPUT",
  "INVALID_STORY_STRUCTURE", "REQUIRED_CAST_MISSING", "HIGH_CONFIDENCE_UNKNOWN_PERSON",
  "REPEATED_CONTENT", "RETRY_EXHAUSTED",
]);

function structuredFailure(failure: GenerationFailurePayload | null) {
  return failure?.code && playerFacingCodes.has(failure.code) ? failure : null;
}

export function generationFailureSummary(failure: GenerationFailurePayload | null) {
  return structuredFailure(failure)?.summary || "故事生成未能完成";
}

export function GenerationFailureDetails({
  failure,
  attempt,
}: {
  failure: GenerationFailurePayload | null;
  attempt?: number | null;
}) {
  const diagnostic = structuredFailure(failure);
  const attempts = diagnostic?.attempts_used ?? attempt;
  const fields = [
    diagnostic?.code,
    typeof attempts === "number" && Number.isInteger(attempts) && attempts > 0
      ? `已尝试 ${attempts} 次` : null,
    diagnostic?.quality_level,
  ].filter(Boolean);
  if (!fields.length) return null;

  return (
    <details className="max-w-prose break-words text-xs">
      <summary className="cursor-pointer select-none font-medium">查看失败详情</summary>
      <div className="mt-2 space-y-1 leading-relaxed opacity-85">
        {diagnostic?.detail && <p>{diagnostic.detail}</p>}
        <p>{fields.join(" · ")}</p>
      </div>
    </details>
  );
}
