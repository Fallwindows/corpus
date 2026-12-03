"use client";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { ClassEditor } from "@/components/projects/ClassEditor";
import { ClassExamples } from "@/components/projects/ClassExamples";
import { GoldUpload } from "@/components/projects/GoldUpload";
import { api, ApiError } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { Markdown } from "@/lib/markdown";
import {
  allowedStatuses, emptyForm, formFromProject, hasErrors, mapProjectError, removedClasses, schemaFor, statusConsequence,
  toCreateBody, toPatchBody, validateForm, type FormErrors, type ProjectConfig, type ProjectForm, type ProjectStatus,
} from "@/lib/projects";

type Banner = { tone: "ok" | "err" | "warn"; text: string; stale?: boolean; restore?: string } | null;

/** Create (no `initial`) and edit (`initial`) in one form. Immutable fields are read-only once the project exists. */
export function ProjectEditor({ initial }: { initial?: ProjectConfig }) {
  const { t, lang } = useI18n();
  const router = useRouter();
  const edit = !!initial;
  const [cur, setCur] = useState<ProjectConfig | undefined>(initial);
  const [form, setForm] = useState<ProjectForm>(() => (initial ? formFromProject(initial) : emptyForm()));
  const [errors, setErrors] = useState<FormErrors>({ classRows: {} });
  const [busy, setBusy] = useState(false);
  const [banner, setBanner] = useState<Banner>(null);
  const [confirm, setConfirm] = useState(false);
  const [flash, setFlash] = useState<string | null>(null);
  // one Idempotency-Key per distinct create body, so a retry of the same request replays instead of duplicating
  const createKey = useRef<{ body: string; key: string } | null>(null);

  const set = <K extends keyof ProjectForm>(k: K, v: ProjectForm[K]) => setForm((f) => ({ ...f, [k]: v }));
  const trialLocked = edit && cur!.status !== "draft";
  const statusChanged = edit && form.status !== cur!.status;
  const spec = schemaFor(form.taskType, form.multi);

  function submit() {
    const e = validateForm(form, edit ? "edit" : "create", cur);
    setErrors(e);
    if (hasErrors(e)) { setBanner({ tone: "err", text: t("pj.fixErrors") }); return; }
    if (statusChanged) { setConfirm(true); return; }
    void save();
  }

  async function save() {
    setConfirm(false);
    setBusy(true);
    setBanner(null);
    try {
      if (!edit) {
        const body = toCreateBody(form);
        const j = JSON.stringify(body);
        if (createKey.current?.body !== j) createKey.current = { body: j, key: crypto.randomUUID() };
        const p = await api.createProject(body, createKey.current.key);
        router.push(`/projects/${p.project_id}?created=1`);
        return;
      }
      const body = toPatchBody(form, cur!);
      if (Object.keys(body).length === 0) { setBanner({ tone: "ok", text: t("pj.nothing") }); return; }
      const p = await api.patchProject(cur!.project_id, body);
      setCur(p);
      setForm(formFromProject(p));
      setBanner({ tone: "ok", text: t("pj.saved", { v: p.config_version }) });
    } catch (e) {
      if (!(e instanceof ApiError)) throw e;
      const m = mapProjectError(e);
      const removed = cur ? removedClasses(form, cur) : [];
      setBanner({
        tone: "err", text: t(m.key as never, m.vars), stale: m.kind === "stale",
        restore: m.kind === "classInUse" ? (removed.includes(m.vars?.cls ?? "") ? m.vars!.cls : removed[0]) : undefined,
      });
    } finally {
      setBusy(false);
    }
  }

  async function reload() {
    try {
      const p = await api.project(cur!.project_id);
      setCur(p);
      setForm(formFromProject(p));
      setBanner(null);
    } catch (e) {
      if (e instanceof ApiError) setBanner({ tone: "err", text: t(mapProjectError(e).key as never, mapProjectError(e).vars) });
    }
  }

  /** Put a removed class back where it was (the server refused its removal). */
  function restore(id: string) {
    const c = cur?.classes.find((x) => x.id === id);
    if (!c || form.classes.some((x) => x.id === id)) return;
    const idx = cur!.classes.findIndex((x) => x.id === id);
    const next = [...form.classes];
    next.splice(Math.min(idx, next.length), 0, { ...c, saved: true });
    set("classes", next);
    setFlash(id);
    setBanner(null);
    setTimeout(() => setFlash(null), 2500);
  }

  const statuses: ProjectStatus[] = allowedStatuses(edit ? cur!.status : null);
  const fieldErr = (k: keyof FormErrors) => (errors[k] && typeof errors[k] === "string" ? <p role="alert" className="err-text">{t(errors[k] as never)}</p> : null);

  return (
    <form onSubmit={(e) => { e.preventDefault(); submit(); }} noValidate data-testid="project-form">
      {banner && (
        <div role={banner.tone === "err" ? "alert" : "status"} className={`callout ${banner.tone}`} data-testid="project-banner">
          {banner.text}
          {banner.restore && <div><button type="button" className="btn" onClick={() => restore(banner.restore!)} data-testid="restore-class">{t("pj.class.restore", { cls: banner.restore })}</button></div>}
          {banner.stale && <div><button type="button" className="btn" onClick={reload}>{t("pj.reload")}</button></div>}
        </div>
      )}

      <section className="card" aria-labelledby="pj-basics">
        <h2 id="pj-basics">{t("pj.section.basics")}</h2>
        <div className="form-grid">
          <label className="fld">
            <span>{t("pj.name")}</span>
            <input value={form.name} onChange={(e) => set("name", e.target.value)} aria-invalid={!!errors.name} data-testid="pj-name" />
            {fieldErr("name")}
          </label>
          <label className="fld">
            <span>{t("pj.vendor")}</span>
            <input value={form.vendor} onChange={(e) => set("vendor", e.target.value)} aria-invalid={!!errors.vendor} data-testid="pj-vendor" />
            {fieldErr("vendor")}
          </label>
          <label className="fld">
            <span>{t("pj.taskType")}</span>
            <select value={form.taskType} disabled={edit} onChange={(e) => { const v = e.target.value as ProjectForm["taskType"]; setForm((f) => ({ ...f, taskType: v, multi: v === "boxes" ? false : f.multi })); }} data-testid="pj-type">
              <option value="boxes">{t("pj.type.boxes")}</option>
              <option value="classification">{t("pj.type.classification")}</option>
            </select>
            {edit && <span className="muted small">{t("pj.immutable")}</span>}
          </label>
          {form.taskType === "classification" && (
            <label className="fld">
              <span>{t("pj.choice")}</span>
              <select value={form.multi ? "multi" : "single"} disabled={edit} onChange={(e) => set("multi", e.target.value === "multi")} data-testid="pj-multi">
                <option value="single">{t("pj.single")}</option>
                <option value="multi">{t("pj.multi")}</option>
              </select>
              {edit && <span className="muted small">{t("pj.immutable")}</span>}
            </label>
          )}
          <div className="fld">
            <span>{t("pj.comparer")}</span>
            <code className="mono" data-testid="pj-comparer">{edit ? cur!.comparer : spec.comparer} ({edit ? `${cur!.schema_id}@${cur!.schema_version}` : `${spec.schema_id}@${spec.schema_version}`})</code>
            {edit && <span className="muted small">{t("pj.immutable")}</span>}
          </div>
        </div>
      </section>

      <section className="card" aria-labelledby="pj-classes">
        <h2 id="pj-classes">{t("pj.section.classes")}</h2>
        <p className="muted small">{t("pj.classesHelp")}</p>
        <ClassEditor classes={form.classes} onChange={(c) => set("classes", c)} errors={errors} flash={flash} />
        {fieldErr("classes")}
      </section>

      <section className="card" aria-labelledby="pj-instr">
        <h2 id="pj-instr">{t("pj.section.instructions")}</h2>
        <div className="split">
          <label className="fld">
            <span>{t("pj.instructions")}</span>
            <textarea rows={12} value={form.instructions_md} onChange={(e) => set("instructions_md", e.target.value)} data-testid="pj-instructions" spellCheck />
            <span className="muted small">{t("pj.instructionsHelp")}</span>
            {fieldErr("instructions")}
          </label>
          <div className="preview" aria-live="polite">
            <div className="preview-head">{t("pj.preview")}</div>
            {form.instructions_md.trim() ? <Markdown source={form.instructions_md} className="md" /> : <p className="muted">{t("pj.previewEmpty")}</p>}
          </div>
        </div>
      </section>

      <section className="card" aria-labelledby="pj-quality">
        <h2 id="pj-quality">{t("pj.section.quality")}</h2>
        <div className="form-grid">
          <label className="fld"><span>{t("pj.reviewRate")}</span>
            <input inputMode="decimal" value={form.reviewPct} onChange={(e) => set("reviewPct", e.target.value)} aria-invalid={!!errors.review} data-testid="pj-review" />
            <span className="muted small">{t("pj.reviewRateHelp")}</span>{fieldErr("review")}</label>
          <label className="fld"><span>{t("pj.doubleRate")}</span>
            <input inputMode="decimal" value={form.doublePct} onChange={(e) => set("doublePct", e.target.value)} aria-invalid={!!errors.double} data-testid="pj-double" />
            <span className="muted small">{t("pj.doubleRateHelp")}</span>{fieldErr("double")}</label>
          <label className="fld"><span>{t("pj.lease")}</span>
            <input inputMode="numeric" value={form.leaseSeconds} onChange={(e) => set("leaseSeconds", e.target.value)} aria-invalid={!!errors.lease} data-testid="pj-lease" />
            <span className="muted small">{t("pj.leaseHelp")}</span>{fieldErr("lease")}</label>
          <label className="fld"><span>{t("pj.trial")}</span>
            <input inputMode="numeric" value={form.trialSize} disabled={trialLocked} onChange={(e) => set("trialSize", e.target.value)} aria-invalid={!!errors.trial} data-testid="pj-trial" />
            <span className="muted small">{trialLocked ? t("pj.trialLocked") : t("pj.trialHelp")}</span>{fieldErr("trial")}</label>
        </div>
      </section>

      <section className="card" aria-labelledby="pj-status">
        <h2 id="pj-status">{t("pj.section.status")}</h2>
        <div role="group" aria-label={t("pj.status.label")} className="chips" style={{ marginTop: 0 }}>
          {statuses.map((s) => (
            <button key={s} type="button" className="chip" aria-pressed={form.status === s} onClick={() => set("status", s)} data-testid={`pj-status-${s}`}>
              {t(`pj.status.${s}`)}
            </button>
          ))}
        </div>
        <p className="muted" data-testid="status-note">{t(statusConsequence(statusChanged ? cur!.status : null, form.status))}</p>
      </section>

      <div className="row sticky-actions">
        <button type="submit" className="btn primary" disabled={busy} data-testid="pj-save">{busy ? t("pj.saving") : edit ? t("pj.save") : t("pj.create")}</button>
        {edit && <span className="muted small">v{cur!.config_version}</span>}
      </div>

      <ConfirmDialog open={confirm} title={t("pj.confirmStatus", { to: t(`pj.status.${form.status}`) })} confirmLabel={t("pj.save")}
        onConfirm={() => void save()} onCancel={() => setConfirm(false)} busy={busy} testId="status-confirm">
        <p>{t(statusConsequence(cur?.status ?? null, form.status))}</p>
      </ConfirmDialog>

      {edit && cur && (
        <>
          <section className="card" aria-labelledby="pj-ex">
            <h2 id="pj-ex">{t("pj.section.examples")}</h2>
            <ClassExamples project={cur} onProject={(p) => { setCur(p); setForm((f) => ({ ...f, classes: f.classes.map((c) => ({ ...c, saved: c.saved || p.classes.some((x) => x.id === c.id) })) })); }} />
            {form.classes.some((c) => !c.saved) && <p className="muted small">{t("pj.ex.unsaved")}</p>}
          </section>
          <section className="card" aria-labelledby="pj-gold">
            <h2 id="pj-gold">{t("pj.section.gold")}</h2>
            <GoldUpload project={cur} />
          </section>
        </>
      )}
      <span hidden>{lang}</span>
    </form>
  );
}
