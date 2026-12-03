// Rapid Resolve data shapes, taken from the contract: interfaces.DecisionCard and friends
// (corpus/contracts/interfaces.py, docs/contracts/openapi.yaml, examples in docs/contracts/decisions-examples.json).
// If this file and the contract ever disagree, the contract wins.
import type { DisputeKind, WorkerStatus } from "../api";
import type { CardType, ChoiceId } from "./decisions";

export interface Box { x: number; y: number; w: number; h: number; cls: string }

/** bbox {boxes}, classify@1 {cls}, classify@2 {tags} */
export interface LabelPayload { boxes?: Box[]; tags?: string[]; cls?: string }

export interface ProjectClass { id: string; label_en: string; label_es: string; color: string }

export interface LabelerCard {
  worker_id: string;
  display_name: string;
  status: WorkerStatus;
  flagged: boolean;
  agreement_rate: number | null;
  checks_passed: number;
  checks_failed: number;
  open_disputes: number;
  /** "3rd fail this week" is fails_this_week = 3 */
  fails_this_week: number;
}

export interface ReviewerCard {
  worker_id: string;
  display_name: string;
  calls: number;
  upheld: number;
  overturned: number;
  upheld_rate: number | null;
  last100_calls: number;
  last100_upheld_rate: number | null;
  below_threshold: boolean;
}

export type Slot = "A" | "B" | "original" | "correction" | "answer" | "gold";

export interface CardLabel {
  slot: Slot;
  payload: LabelPayload;
  schema_id: string;
  schema_version: number;
  label_id?: string | null;
  task_ref?: string | null;
  dispute_ref?: string | null;
  created_at?: string | null;
  worker?: LabelerCard | null;
  reviewer?: ReviewerCard | null;
}

export interface MatchPair { a: number; b: number; score: number; ok: boolean }
export interface ClassMismatch { a: number; b: number; a_cls: string; b_cls: string; score: number }

/** Comparer.explain(): indexes are into each side's own item list, in payload order. */
export interface MatchDetail {
  comparer: string;
  version: number;
  kind: "boxes" | "segments" | "tags" | "class" | "text";
  score: number;
  agreed: boolean;
  threshold: number | null;
  threshold_name: string | null;
  matched: MatchPair[];
  class_mismatches: ClassMismatch[];
  unmatched_a: number[];
  unmatched_b: number[];
  tags: { common: string[]; only_a: string[]; only_b: string[] } | null;
}

export interface CardChoiceDef { id: ChoiceId; key: string; label: string; requires_note: boolean }

export interface CardReview {
  review_id: string;
  reviewer: ReviewerCard | null;
  decision: "approve" | "reject" | "fix";
  outcome: "approve" | "reject" | null;
  /** chips joined, then ": note" when there is one: "wrong_class, extra_box: the note" */
  reason: string | null;
  correction_id: string | null;
  is_recheck: boolean;
  created_at: string;
}

export interface Suggestion { choice: ChoiceId; reason: string }

export interface CardResolution {
  choice: string | null;
  resolved_by: string | null;
  resolutions: Record<string, "approve" | "reject" | "accept_correction">;
  note: string | null;
  reasons: string[];
  mode: "rapid" | "detail" | "bulk" | null;
  resolved_at: string | null;
}

export interface DecisionCardData {
  card_ref: string;
  card_type: CardType;
  state: "open" | "resolved";
  project: {
    project_id: string; name: string; schema_id: string; schema_version: number; classes: ProjectClass[];
    instructions_md: string; multi_label: boolean; comparer: string;
  };
  created_at: string;
  dispute_refs: string[];
  asset: {
    asset_id: string; media_type: string; width: number | null; height: number | null;
    image_url: string | null; image_expires_at?: string | null;
  };
  labels: CardLabel[];
  comparison: { between: [Slot, Slot]; detail: MatchDetail } | null;
  score: number | null;
  review: CardReview | null;
  /** null on audited cards (the server never shows a suggestion there) */
  suggestion: Suggestion | null;
  choices: CardChoiceDef[];
  class_pairs: string[];
  /** a blind second look at a card another admin already resolved: only the answer is recorded */
  audit: boolean;
  resolution: CardResolution | null;
}

export interface DecisionList { cards: DecisionCardData[]; queue_size: number }

export type QueueOrder = "oldest" | "labeler" | "class_pair";

export interface QueueFilter {
  order: QueueOrder;
  project_id?: string;
  labeler_id?: string;
  kind?: CardType;
  class_pair?: string;
}

export interface DecisionResolveBody {
  choice: ChoiceId;
  reasons: string[];
  note: string | null;
  decision_ms: number;
  mode: "rapid" | "detail" | "bulk";
  suggestion_shown: ChoiceId | null;
  suggestion_accepted: boolean | null;
  /** true ONLY when answering a card served with `audit: true`; with false a resolved card is always 409 */
  audit?: boolean;
}

export interface DecisionResolveResult {
  card_ref: string;
  choice: ChoiceId;
  results: { dispute_ref: string; task_ref: string; task_state: string }[];
  audit_recorded: boolean;
}

export interface DecisionHoldResult {
  card_ref: string; held: boolean; held_by: string | null; ttl_s: number; best_effort: boolean; skipped: boolean;
}

export interface BulkFilter { kind: CardType; project_id?: string; labeler_id?: string; class_pair?: string }

/** A real run needs `note` and `expected_count` (1..200) and an Idempotency-Key; a dry run needs none of them (decisions.md #84). */
export interface BulkBody {
  filter: BulkFilter;
  choice: ChoiceId;
  note?: string;
  expected_count?: number;
  dry_run?: boolean;
}

export interface BulkResult {
  count: number; resolved: number; replayed: number; failed: number;
  items: { card_ref: string; status: "resolved" | "replayed" | "failed"; error_code?: string | null; message?: string | null }[];
  /** dry run only */
  dry_run?: boolean;
  /** dry run only: more than 200 cards match, so a real run is refused (count is then 201) */
  capped?: boolean;
  /** dry run only: the first 6 cards */
  preview?: DecisionCardData[];
}

export interface ResolveStats {
  window_days: number;
  resolved_cards: number;
  median_decision_ms: number | null;
  queue: Record<string, number>;
  suggestions_shown: number;
  suggestions_accepted: number;
  suggestion_acceptance: number | null;
  /** what the server would have suggested on every resolved card, against what the admin chose */
  suggestions_made: number;
  suggestions_matched: number;
  suggestion_accuracy: number | null;
  suggestion_accuracy_hidden: number | null;
  audits_settled: number;
  audits_agreed: number;
  admin_agreement_rate: number | null;
  audits_open: number;
  recent_audit_disagreements: { card_ref: string; first_admin: string; first_choice: string; second_admin: string; second_choice: string; settled_at: string }[];
  reviewers: {
    worker_id: string; display_name: string; calls: number; upheld: number; overturned: number;
    upheld_rate: number | null; last100_calls: number; last100_upheld_rate: number | null; flagged: boolean;
  }[];
}

export type DisputeState = "open" | "resolved";

export interface DisputeViewFull {
  dispute_ref: string;
  task_ref: string;
  kind: DisputeKind;
  asset_id: string;
  labeler_id: string | null;
  created_at: string;
  state: DisputeState;
  project_id?: string | null;
  card_ref?: string | null;
  resolution?: "approve" | "reject" | "accept_correction" | null;
  resolved_by?: string | null;
  resolved_at?: string | null;
  resolution_note?: string | null;
  choice?: string | null;
  mode?: "rapid" | "detail" | "bulk" | null;
}

export interface DisputePage { items: DisputeViewFull[]; next_cursor: string | null }
export interface DisputeDetail { dispute: DisputeViewFull; card: DecisionCardData }
