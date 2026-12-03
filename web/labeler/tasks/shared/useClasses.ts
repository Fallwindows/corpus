"use client";

import { useMemo } from "react";
import { useApp } from "@/components/AppProvider";
import type { ProjectBrief } from "@/lib/api";
import { classSet, type ClassSet } from "@/lib/classes";

/** The project's classes (or the fallback list), labelled in the current language. */
export function useClasses(project: ProjectBrief): ClassSet {
  const { lang } = useApp();
  return useMemo(() => classSet(project, lang), [project, lang]);
}
