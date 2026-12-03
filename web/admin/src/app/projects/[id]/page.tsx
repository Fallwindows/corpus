"use client";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { Suspense, useCallback } from "react";
import { ErrorBox, PageHead, Skeleton } from "@/components/bits";
import { ProjectEditor } from "@/components/projects/ProjectEditor";
import { api } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { useLoad } from "@/lib/useLoad";

function Inner() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const created = useSearchParams().get("created") === "1";
  const fn = useCallback((s: AbortSignal) => api.project(id, s), [id]);
  const { data, error, loading, reload } = useLoad(fn);
  return (
    <>
      <p className="back"><Link href="/projects">← {t("pj.back")}</Link></p>
      <PageHead title={data ? data.name : t("pj.editTitle")}>
        {data && <span className={`badge ps-${data.status}`}>{t(`pj.status.${data.status}`)}</span>}
      </PageHead>
      {created && data && <div className="callout ok" role="status" data-testid="created-note">{t("pj.created", { status: t(`pj.status.${data.status}`) })}</div>}
      {error && (error.status === 404 ? <div className="callout warn" role="alert">{t("pj.notFound")}</div> : <ErrorBox error={error} onRetry={reload} />)}
      {loading && !data && <Skeleton lines={8} />}
      {data && <ProjectEditor initial={data} />}
    </>
  );
}

export default function ProjectPage() {
  return <Suspense fallback={null}><Inner /></Suspense>;
}
