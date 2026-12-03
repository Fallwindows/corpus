"use client";

import type { ProjectBrief } from "@/lib/api";
import { classSet } from "@/lib/classes";
import { Markdown } from "@/lib/markdown";
import { lsGet, lsSet } from "@/lib/storage";
import { useApp } from "./AppProvider";
import { Sheet } from "./Sheet";
import s from "./Instructions.module.css";

/** One "seen" flag per worker + project + config version: a changed project config shows the instructions again. */
export const instructionsKey = (worker: string, projectId: string, configVersion: number) =>
  `corpus.instructions.${worker}.${projectId}.v${configVersion}`;

/** Whether this brief has anything worth opening the drawer for. */
export function hasInstructions(p: ProjectBrief): boolean {
  return !!p.instructions_md.trim() || Object.values(p.class_examples ?? {}).some((e) => e?.positive?.length || e?.negative?.length);
}

/** True the first time (per worker/project/config version) and marks it seen. */
export function firstTimeFor(worker: string, projectId: string, p: ProjectBrief): boolean {
  if (!hasInstructions(p)) return false;
  const k = instructionsKey(worker, projectId, p.config_version);
  if (lsGet(k)) return false;
  lsSet(k, new Date().toISOString());
  return true;
}

const Check = () => (
  <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>
);
const Cross = () => (
  <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="M4 4l8 8M12 4l-8 8" /></svg>
);

/**
 * Picture-led instructions: per-class example cards first ("this is a calf" / "this is not"), then
 * the project's markdown. Bottom sheet on phones, right-hand drawer on desktop.
 */
export function InstructionsDrawer({ open, onClose, project }: { open: boolean; onClose: () => void; project: ProjectBrief }) {
  const { t, lang } = useApp();
  const cs = classSet(project, lang);
  const withEx = cs.list.filter((c) => { const e = cs.examples(c.id); return e.positive.length || e.negative.length; });
  return (
    <Sheet open={open} onClose={onClose} variant="drawer" testId="instructions" tone="info"
      title={project.name || t("instructionsTitle")}
      footer={<button type="button" className="btn" onClick={onClose} data-testid="instructions-done">{t("gotIt")}</button>}>
      {withEx.length > 0 && (
        <section className={s.examples} aria-label={t("examplesTitle")}>
          {withEx.map((c) => {
            const e = cs.examples(c.id);
            const name = cs.label(c.id);
            return (
              <article key={c.id} className={s.card} data-testid={`example-card-${c.id}`}>
                <h3 className={s.cardTitle}>
                  <span className={s.swatch} style={{ background: c.color }} aria-hidden="true" />{name}
                </h3>
                {e.positive.length > 0 && (
                  <figure className={s.fig}>
                    <figcaption className={`${s.cap} ${s.yes}`}><Check />{t("thisIs", { cls: name })}</figcaption>
                    <div className={s.row}>
                      {e.positive.slice(0, 3).map((u, i) => (
                        // eslint-disable-next-line @next/next/no-img-element -- presigned example crops
                        <img key={i} src={u} alt={t("thisIs", { cls: name })} className={`${s.img} ${s.imgYes}`} referrerPolicy="no-referrer" draggable={false} />
                      ))}
                    </div>
                  </figure>
                )}
                {e.negative.length > 0 && (
                  <figure className={s.fig}>
                    <figcaption className={`${s.cap} ${s.no}`}><Cross />{t("thisIsNot", { cls: name })}</figcaption>
                    <div className={s.row}>
                      {e.negative.slice(0, 3).map((u, i) => (
                        // eslint-disable-next-line @next/next/no-img-element -- presigned example crops
                        <img key={i} src={u} alt={t("thisIsNot", { cls: name })} className={`${s.img} ${s.imgNo}`} referrerPolicy="no-referrer" draggable={false} />
                      ))}
                    </div>
                  </figure>
                )}
              </article>
            );
          })}
        </section>
      )}
      {withEx.length === 0 && cs.list.length > 0 && project.classes.length > 0 && (
        <ul className={s.classList} aria-label={t("className")}>
          {cs.list.map((c) => (
            <li key={c.id}><span className={s.swatch} style={{ background: c.color }} aria-hidden="true" />{cs.label(c.id)}</li>
          ))}
        </ul>
      )}
      {project.instructions_md.trim() && <Markdown source={project.instructions_md} className={s.md} />}
    </Sheet>
  );
}
