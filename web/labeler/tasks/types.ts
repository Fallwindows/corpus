import type { ComponentType } from "react";
import type { AssetView, ProjectBrief } from "@/lib/api";
import type { MediaStatus } from "@/components/MediaView";
import type { MsgKey } from "@/lib/i18n";

/** What every task UI is told about the task: the media, the project brief from the lease, the schema version. */
export interface TaskCtx {
  asset: AssetView;
  /** `lease.project`, normalised by lib/classes.briefOf (never missing) */
  project: ProjectBrief;
  schemaVersion: number;
}

/**
 * Props every task-type editor receives. `draft` is the task UI's own state (persisted locally).
 * mode "label" starts from emptyDraft; mode "fix" (reviewer fix, next phase) starts from
 * `fromPayload(label_under_review)` — the editor itself behaves the same.
 */
export interface EditorProps<D> extends TaskCtx {
  workerId: string;
  draft: D;
  onChange: (d: D) => void;
  /** called by the editor's keyboard shortcut (Ctrl/Cmd+Enter) */
  onSubmitShortcut?: () => void;
  disabled?: boolean;
  /** media load state; the runner blocks submit unless it is "ok" or "placeholder" */
  onMediaStatus?: (s: MediaStatus) => void;
  mode?: "label" | "fix";
}

/** Read-only rendering of a submitted payload (reviewer screen). */
export interface ViewerProps extends TaskCtx {
  workerId: string;
  payload: unknown;
  onMediaStatus?: (s: MediaStatus) => void;
}

/** Before/after of one label (My work, feedback, your calls). `view` picks what to draw. */
export type DiffView = "yours" | "corrected" | "both";
export interface DiffProps extends TaskCtx {
  workerId: string;
  before: unknown;
  after: unknown;
  view: DiffView;
}

/**
 * A task UI = (schema_id, schema_version) + components + draft<->payload mapping. Adding a task
 * type means adding one entry to tasks/registry.ts; pages never import a specific task UI.
 */
export interface TaskUI<D = unknown> {
  schemaId: string;
  versions: number[];
  /** media types this UI can label; others render the media with a note and only allow skipping */
  mediaTypes: string[];
  emptyDraft: (ctx: TaskCtx) => D;
  /** A submitted payload as a draft (pre-fills the editor in fix mode); null if it cannot be read. */
  fromPayload: (payload: unknown, ctx: TaskCtx) => D | null;
  toPayload: (d: D, ctx: TaskCtx) => Record<string, unknown>;
  /** an i18n key if the user should confirm before submitting (e.g. no boxes) */
  confirmKey?: (d: D, ctx: TaskCtx) => MsgKey | null;
  /** an i18n key if the draft cannot be submitted yet (e.g. no tag picked); shown instead of sending */
  blockKey?: (d: D, ctx: TaskCtx) => MsgKey | null;
  Editor: ComponentType<EditorProps<D>>;
  Viewer: ComponentType<ViewerProps>;
  /** before/after of a corrected label (optional: without it the screens show the "before" with the Viewer) */
  Diff?: ComponentType<DiffProps>;
}
