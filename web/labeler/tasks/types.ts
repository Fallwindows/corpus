import type { ComponentType } from "react";
import type { AssetView } from "@/lib/api";
import type { MediaStatus } from "@/components/MediaView";

/** Props every task-type editor receives. `draft` is the task UI's own state (persisted locally). */
export interface EditorProps<D> {
  asset: AssetView;
  workerId: string;
  draft: D;
  onChange: (d: D) => void;
  /** called by the editor's keyboard shortcut (Ctrl/Cmd+Enter) */
  onSubmitShortcut?: () => void;
  disabled?: boolean;
  /** media load state; the runner blocks submit unless it is "ok" or "placeholder" */
  onMediaStatus?: (s: MediaStatus) => void;
}

/** Read-only rendering of a submitted payload (reviewer screen). */
export interface ViewerProps {
  asset: AssetView;
  workerId: string;
  payload: unknown;
  onMediaStatus?: (s: MediaStatus) => void;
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
  emptyDraft: (asset: AssetView) => D;
  toPayload: (d: D, asset: AssetView) => Record<string, unknown>;
  /** returns an i18n message key if the user should confirm before submitting (e.g. empty) */
  confirmKey?: (d: D) => string | null;
  Editor: ComponentType<EditorProps<D>>;
  Viewer: ComponentType<ViewerProps>;
}
