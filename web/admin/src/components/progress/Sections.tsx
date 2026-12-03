"use client";
import { useI18n, type Key } from "@/lib/i18n";
import { hasWork, rateText, type ProjectProgress, type VendorProgress } from "@/lib/progress";
import { DayChart, DisagreementChart, StateChart } from "./Charts";
import { ExportPanel } from "./ExportPanel";

function Tile({ label, value, note, testid }: { label: string; value: string; note?: string; testid?: string }) {
  return (
    <div className="tile" data-testid={testid}>
      <div className="tile-n">{value}</div>
      <div className="tile-l">{label}</div>
      {note && <div className="muted small">{note}</div>}
    </div>
  );
}

/** Totals for a vendor or a project: assets, tasks, and the two rates (an em dash plus words when there is nothing to rate). */
function Totals({ p, id }: { p: Pick<ProjectProgress, "assets" | "tasks_total" | "approval_rate" | "agreement_rate" | "pairs_compared">; id: string }) {
  const { t } = useI18n();
  return (
    <div className="tiles" data-testid={`${id}-totals`}>
      <Tile label={t("pg.assets")} value={p.assets.toLocaleString()} />
      <Tile label={t("pg.tasks")} value={p.tasks_total.toLocaleString()} />
      <Tile label={t("pg.approval")} value={rateText(p.approval_rate)} note={p.approval_rate === null ? t("pg.approval.none") : t("pg.approval.note")} testid={`${id}-approval`} />
      <Tile label={t("pg.agreement")} value={rateText(p.agreement_rate)} note={p.agreement_rate === null ? t("pg.agreement.none") : t("pg.agreement.note", { n: p.pairs_compared })} testid={`${id}-agreement`} />
    </div>
  );
}

export function ProjectCard({ p }: { p: ProjectProgress }) {
  const { t } = useI18n();
  const id = `project-${p.project_id}`;
  return (
    <article className="card project-card" aria-labelledby={`${id}-h`} data-testid="project-card" data-project={p.project_id}>
      <h3 id={`${id}-h`}>
        {p.name} <span className="badge">{t(`pj.status.${p.status}` as Key)}</span>
      </h3>
      <Totals p={p} id={id} />
      {!hasWork(p) && <p className="muted small">{t("pg.noWork")}</p>}
      <div className="charts">
        <StateChart tasks={p.tasks} testid={`${id}-states`} />
        <DayChart days={p.labels_per_day} testid={`${id}-days`} />
        <DisagreementChart rows={p.top_disagreements} sample={p.disagreement_sample} testid={`${id}-dis`} />
      </div>
      <ExportPanel projectId={p.project_id} name={p.name} />
    </article>
  );
}

export function VendorSection({ v, index }: { v: VendorProgress; index: number }) {
  const { t } = useI18n();
  const id = `vendor-${index}`;
  return (
    <section className="vendor" aria-labelledby={`${id}-h`} data-testid="vendor-section" data-vendor={v.vendor ?? ""}>
      <h2 id={`${id}-h`}>{v.vendor ?? t("pg.vendor.none")}</h2>
      <div className="card">
        <Totals p={v} id={id} />
        <StateChart tasks={v.tasks} testid={`${id}-states`} />
      </div>
      <h3 className="sr-only">{t("pg.projects")}</h3>
      {v.projects.map((p) => <ProjectCard key={p.project_id} p={p} />)}
    </section>
  );
}
