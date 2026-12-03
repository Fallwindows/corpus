"use client";
import { useState } from "react";
import { api, ApiError } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { buildGoldAnswer, checkImageFile, mapProjectError, sha256Hex, type ProjectConfig } from "@/lib/projects";
import { putFile } from "@/lib/upload";

type Phase = "ready" | "hashing" | "ticket" | "putting" | "done" | "error";
interface Item {
  id: string; // also the Idempotency-Key for this file's ticket, kept for every retry
  file: File;
  picked: string[];
  json: string;
  phase: Phase;
  pct: number;
  error: string | null;
}

/** Gold upload: pick files, give each its answer, presigned PUTs one by one with per-file errors and progress. */
export function GoldUpload({ project }: { project: ProjectConfig }) {
  const { t, lang } = useI18n();
  const [items, setItems] = useState<Item[]>([]);
  const [running, setRunning] = useState(false);
  const isClassify = project.schema_id === "classify";
  const multi = project.schema_id === "classify" && project.schema_version === 2 && project.multi_label;
  const patch = (id: string, p: Partial<Item>) => setItems((cur) => cur.map((i) => (i.id === id ? { ...i, ...p } : i)));

  function pick(files: FileList | null) {
    if (!files) return;
    const next: Item[] = [...files].map((file) => {
      const bad = checkImageFile(file);
      return { id: crypto.randomUUID(), file, picked: [], json: "[]", phase: bad ? "error" : "ready", pct: 0, error: bad ? t(bad as never) : null } as Item;
    });
    setItems((cur) => [...cur, ...next]);
  }

  async function one(it: Item): Promise<void> {
    const ans = buildGoldAnswer(project.schema_id, project.schema_version, project.classes, { picked: it.picked, json: it.json });
    if (!ans.ok) return patch(it.id, { phase: "error", error: t(ans.key as never, ans.vars) });
    try {
      patch(it.id, { phase: "hashing", error: null, pct: 0 });
      const sha = await sha256Hex(await it.file.arrayBuffer());
      patch(it.id, { phase: "ticket" });
      const tk = await api.goldUpload(project.project_id, { filename: it.file.name, content_type: it.file.type, sha256: sha, gold_answer: ans.answer }, it.id);
      patch(it.id, { phase: "putting" });
      try {
        await putFile(tk, it.file, (pct) => patch(it.id, { pct }));
      } catch (e) {
        return patch(it.id, { phase: "error", error: t("pj.gold.putFailed", { code: (e as Error).message }) });
      }
      patch(it.id, { phase: "done", pct: 100 });
    } catch (e) {
      const m = e instanceof ApiError ? mapProjectError(e) : null;
      patch(it.id, { phase: "error", error: m ? t(m.key as never, m.vars) : (e as Error).message });
    }
  }

  async function run() {
    setRunning(true);
    for (const it of items.filter((i) => i.phase === "ready" || (i.phase === "error" && !checkImageFile(i.file)))) await one(it);
    setRunning(false);
  }

  const todo = items.filter((i) => i.phase === "ready" || (i.phase === "error" && !checkImageFile(i.file))).length;
  const done = items.filter((i) => i.phase === "done").length;
  const bad = items.filter((i) => i.phase === "error").length;
  const name = (c: { label_en: string; label_es: string }) => (lang === "es" ? c.label_es : c.label_en);

  if (!["bbox", "classify"].includes(project.schema_id)) return <p className="muted">{t("pj.gold.unsupported")}</p>;
  return (
    <div>
      <p className="muted small">{t("pj.gold.help")}</p>
      {project.status === "draft" && <p className="muted small">{t("pj.gold.draftNote")}</p>}
      <label className="btn file-btn">
        {t("pj.gold.pick")}
        <input type="file" multiple accept="image/jpeg,image/png,image/webp" className="sr-only" data-testid="gold-files" onChange={(e) => { pick(e.target.files); e.target.value = ""; }} />
      </label>
      {items.length > 0 && (
        <ul className="gold-list" data-testid="gold-list">
          {items.map((it) => (
            <li key={it.id} className={`gold-item ph-${it.phase}`} data-testid="gold-item">
              <div className="gold-head">
                <span className="mono">{it.file.name}</span>
                <span className="muted small">{(it.file.size / 1024).toFixed(0)} KB</span>
                <span className={`gold-state ${it.phase}`} data-testid="gold-state">
                  {t(`pj.gold.status.${it.phase}` as never, { p: it.pct })}
                </span>
                {it.phase !== "putting" && it.phase !== "hashing" && it.phase !== "ticket" && (
                  <button type="button" className="link-btn" onClick={() => setItems((c) => c.filter((x) => x.id !== it.id))}>{t("pj.gold.remove")}</button>
                )}
              </div>
              {(it.phase === "ready" || it.phase === "error") && !checkImageFile(it.file) && (
                isClassify ? (
                  <fieldset className="gold-answer">
                    <legend>{t("pj.gold.answer")}</legend>
                    {project.classes.map((c) => (
                      <label key={c.id} className="chk">
                        <input type={multi ? "checkbox" : "radio"} name={`g-${it.id}`} checked={it.picked.includes(c.id)}
                          onChange={(e) => patch(it.id, { picked: multi ? (e.target.checked ? [...it.picked, c.id] : it.picked.filter((x) => x !== c.id)) : [c.id] })} />
                        {name(c)}
                      </label>
                    ))}
                  </fieldset>
                ) : (
                  <label className="fld">
                    <span>{t("pj.gold.json")}</span>
                    <textarea rows={3} className="mono" value={it.json} spellCheck={false} onChange={(e) => patch(it.id, { json: e.target.value })} />
                    <span className="muted small">{t("pj.gold.jsonHelp")}</span>
                  </label>
                )
              )}
              {it.phase === "putting" && <progress max={100} value={it.pct} aria-label={t("pj.gold.status.putting", { p: it.pct })} />}
              {it.error && <p role="alert" className="err-text" data-testid="gold-error">{it.error}</p>}
            </li>
          ))}
        </ul>
      )}
      {items.length > 0 && (
        <div className="row">
          <button type="button" className="btn primary" disabled={running || todo === 0} onClick={run} data-testid="gold-upload">
            {running ? t("pj.gold.uploading") : t("pj.gold.upload", { n: todo })}
          </button>
          <button type="button" className="btn" disabled={running} onClick={() => setItems((c) => c.filter((i) => i.phase !== "done"))}>{t("pj.gold.clear")}</button>
          {(done > 0 || bad > 0) && <span role="status" className="muted" data-testid="gold-summary">{t("pj.gold.summary", { ok: done, bad })}</span>}
        </div>
      )}
    </div>
  );
}
