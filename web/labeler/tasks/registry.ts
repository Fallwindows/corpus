/**
 * Task-UI registry: (schema_id, schema_version) -> TaskUI. To add a task type, implement a TaskUI
 * in tasks/<type>/ and add it to UIS below. Nothing else in the app needs to change.
 */
import type { TaskUI } from "./types";
import { BboxEditor, BboxViewer, BBOX_CLASSES, type BboxDraft } from "./bbox/BboxEditor";
import { toPayload } from "./bbox/geometry";

const bbox: TaskUI<BboxDraft> = {
  schemaId: "bbox",
  versions: [1],
  mediaTypes: ["image"],
  emptyDraft: () => ({ boxes: [], cls: BBOX_CLASSES[0] }),
  // Boxes are already clamped to the rendered dims while drawing; unknown asset dims => no extra clamp.
  toPayload: (d, asset) =>
    toPayload(d.boxes, asset.width ?? 1_000_000, asset.height ?? 1_000_000) as unknown as Record<string, unknown>,
  confirmKey: (d) => (d.boxes.length === 0 ? "noBoxesConfirm" : null),
  Editor: BboxEditor,
  Viewer: BboxViewer,
};

const UIS: TaskUI<never>[] = [bbox as unknown as TaskUI<never>];

export function findTaskUI(schemaId: string, version: number): TaskUI<unknown> | null {
  const ui = UIS.find((u) => u.schemaId === schemaId && u.versions.includes(version));
  return (ui as unknown as TaskUI<unknown>) ?? null;
}
