/**
 * Task-UI registry: (schema_id, schema_version) -> TaskUI. To add a task type, implement a TaskUI
 * in tasks/<type>/ and add it to UIS below. Nothing else in the app needs to change.
 */
import { classesOf } from "@/lib/classes";
import type { TaskUI } from "./types";
import { BboxDiff, BboxEditor, BboxViewer, type BboxDraft } from "./bbox/BboxEditor";
import { fromPayload as boxesFromPayload, toPayload as boxesToPayload } from "./bbox/geometry";
import { ClassifyDiff, ClassifyEditor, ClassifyViewer } from "./classify/ClassifyEditor";
import { fromPayload as tagsFromPayload, isMulti, toPayload as tagsToPayload, type ClassifyDraft } from "./classify/payload";

const bbox: TaskUI<BboxDraft> = {
  schemaId: "bbox",
  versions: [1],
  mediaTypes: ["image"],
  emptyDraft: ({ project }) => ({ boxes: [], cls: classesOf(project)[0].id }),
  fromPayload: (p, { project }) => {
    const boxes = boxesFromPayload(p);
    return boxes ? { boxes, cls: boxes[0]?.cls || classesOf(project)[0].id } : null;
  },
  // Boxes are already clamped to the rendered dims while drawing; unknown asset dims => no extra clamp.
  toPayload: (d, { asset }) =>
    boxesToPayload(d.boxes, asset.width ?? 1_000_000, asset.height ?? 1_000_000) as unknown as Record<string, unknown>,
  confirmKey: (d) => (d.boxes.length === 0 ? "noBoxesConfirm" : null),
  Editor: BboxEditor,
  Viewer: BboxViewer,
  Diff: BboxDiff,
};

/** classify@1 (one class) and classify@2 (tags; multi when project.multi_label). */
const classify: TaskUI<ClassifyDraft> = {
  schemaId: "classify",
  versions: [1, 2],
  mediaTypes: ["image"],
  emptyDraft: () => ({ tags: [] }),
  fromPayload: (p) => tagsFromPayload(p),
  toPayload: (d, { schemaVersion, project }) => tagsToPayload(d, schemaVersion, isMulti(schemaVersion, project.multi_label)),
  blockKey: (d, { schemaVersion, project }) =>
    d.tags.length ? null : isMulti(schemaVersion, project.multi_label) ? "pickAtLeastOne" : "pickOneFirst",
  Editor: ClassifyEditor,
  Viewer: ClassifyViewer,
  Diff: ClassifyDiff,
};

const UIS: TaskUI<never>[] = [bbox as unknown as TaskUI<never>, classify as unknown as TaskUI<never>];

export function findTaskUI(schemaId: string, version: number): TaskUI<unknown> | null {
  const ui = UIS.find((u) => u.schemaId === schemaId && u.versions.includes(version));
  return (ui as unknown as TaskUI<unknown>) ?? null;
}
