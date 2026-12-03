"use client";
import Link from "next/link";
import { PageHead } from "@/components/bits";
import { ProjectEditor } from "@/components/projects/ProjectEditor";
import { useI18n } from "@/lib/i18n";

export default function NewProjectPage() {
  const { t } = useI18n();
  return (
    <>
      <p className="back"><Link href="/projects">← {t("pj.back")}</Link></p>
      <PageHead title={t("pj.createTitle")} />
      <ProjectEditor />
    </>
  );
}
