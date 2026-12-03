"use client";
import Link from "next/link";
import { useCallback, useMemo, useState } from "react";
import { ErrorBox, PageHead, TableSkeleton } from "@/components/bits";
import { api } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { groupByVendor, taskTypeOf, type ProjectConfig, type ProjectStatus } from "@/lib/projects";
import { useLoad } from "@/lib/useLoad";
import { formatAge } from "@/lib/util";

const STATUSES: ProjectStatus[] = ["draft", "active", "archived"];

export default function ProjectsPage() {
  const { t } = useI18n();
  const fn = useCallback((s: AbortSignal) => api.projects(undefined, s), []);
  const { data, error, loading, reload } = useLoad(fn);
  const [status, setStatus] = useState<ProjectStatus | "all">("all");
  const rows = useMemo(() => (data ?? []).filter((p) => status === "all" || p.status === status), [data, status]);
  const groups = useMemo(() => groupByVendor(rows), [rows]);
  const count = (s: ProjectStatus) => (data ?? []).filter((p) => p.status === s).length;

  const typeLabel = (p: ProjectConfig) => {
    const k = taskTypeOf(p);
    return k === "classification" ? `${t("pj.type.classification")} · ${t(p.multi_label ? "pj.multi" : "pj.single")}` : t(`pj.type.${k}` as never);
  };

  return (
    <>
      <PageHead title={t("pj.title")}>
        <button type="button" className="btn" onClick={reload}>{t("common.refresh")}</button>
        <Link href="/projects/new" className="btn primary" data-testid="new-project">{t("pj.new")}</Link>
      </PageHead>
      <p className="muted">{t("pj.intro")}</p>
      {error && <ErrorBox error={error} onRetry={reload} />}
      <div role="group" aria-label={t("pj.statusFilter")} className="chips">
        <button type="button" className="chip" aria-pressed={status === "all"} onClick={() => setStatus("all")}>{t("common.all")} <b>{data?.length ?? 0}</b></button>
        {STATUSES.map((s) => (
          <button key={s} type="button" className="chip" aria-pressed={status === s} onClick={() => setStatus(s)}>{t(`pj.status.${s}`)} <b>{count(s)}</b></button>
        ))}
      </div>
      {loading && !data ? <TableSkeleton rows={5} /> : groups.length === 0 ? <p className="muted">{t("pj.empty")}</p> : (
        groups.map((g) => (
          <section key={g.vendor ?? "none"} className="card vendor" aria-labelledby={`v-${g.vendor ?? "none"}`} data-testid="vendor-group">
            <h2 id={`v-${g.vendor ?? "none"}`}>{g.vendor ?? t("pj.noVendor")} <span className="muted small">({g.rows.length})</span></h2>
            <div className="table-wrap cards-sm" role="region" aria-label={g.vendor ?? t("pj.noVendor")} tabIndex={0}>
              <table className="data">
                <caption className="sr-only">{g.vendor ?? t("pj.noVendor")}</caption>
                <thead><tr>
                  <th scope="col"><span className="th-plain">{t("pj.col.name")}</span></th>
                  <th scope="col"><span className="th-plain">{t("pj.col.type")}</span></th>
                  <th scope="col"><span className="th-plain">{t("pj.col.status")}</span></th>
                  <th scope="col" className="num"><span className="th-plain">{t("pj.col.classes")}</span></th>
                  <th scope="col" className="num"><span className="th-plain">{t("pj.col.version")}</span></th>
                  <th scope="col"><span className="th-plain">{t("pj.col.updated")}</span></th>
                </tr></thead>
                <tbody>
                  {g.rows.map((p) => (
                    <tr key={p.project_id} data-testid="project-row">
                      <td data-label={t("pj.col.name")}><Link href={`/projects/${p.project_id}`} className="strong">{p.name}</Link></td>
                      <td data-label={t("pj.col.type")}>{typeLabel(p)}</td>
                      <td data-label={t("pj.col.status")}><span className={`badge ps-${p.status}`}>{t(`pj.status.${p.status}`)}</span></td>
                      <td data-label={t("pj.col.classes")} className="num">
                        <span className="dots">{p.classes.slice(0, 8).map((c) => <span key={c.id} className="cls-dot" style={{ background: c.color }} title={c.label_en} />)}</span> {p.classes.length}
                      </td>
                      <td data-label={t("pj.col.version")} className="num">{p.config_version}</td>
                      <td data-label={t("pj.col.updated")}>{p.updated_at ? formatAge(p.updated_at) : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        ))
      )}
    </>
  );
}
