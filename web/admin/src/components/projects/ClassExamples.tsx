"use client";
import { useRef, useState } from "react";
import { api, ApiError } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { checkImageFile, mapProjectError, MAX_EXAMPLES, type ProjectConfig } from "@/lib/projects";
import { putFile } from "@/lib/upload";

const DEMO_PREVIEW = process.env.NEXT_PUBLIC_DEMO_MODE === "1" && process.env.NEXT_PUBLIC_LOCAL_MODE !== "1";

/**
 * Per-class example crops ("this is X" / "this is not"). Upload goes through the presigned class-examples route.
 * GET /projects returns S3 keys, not links, so an image shows as a thumbnail only in the session that uploaded it
 * (and in the demo, whose fake stores the bytes); otherwise as a stored-image tile. See decisions-ui-admin.md.
 */
export function ClassExamples({ project, onProject }: { project: ProjectConfig; onProject: (p: ProjectConfig) => void }) {
  const { t, lang } = useI18n();
  const [previews, setPreviews] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<Record<string, string>>({});
  const keys = useRef<Record<string, string>>({});

  const say = (cid: string, v: string | null) => setMsg((m) => { const n = { ...m }; if (v) n[cid] = v; else delete n[cid]; return n; });

  async function add(cid: string, kind: "positive" | "negative", file: File) {
    const bad = checkImageFile(file);
    if (bad) return say(cid, t(bad as never));
    say(cid, null);
    const slot = `${cid}/${kind}`;
    setBusy(slot);
    try {
      const idem = keys.current[`${slot}/${file.name}/${file.size}`] ??= crypto.randomUUID();
      const tk = await api.classExample(project.project_id, { class_id: cid, kind, content_type: file.type }, idem);
      await putFile(tk, file);
      setPreviews((p) => ({ ...p, [tk.key]: URL.createObjectURL(file) }));
      onProject(await api.project(project.project_id));
    } catch (e) {
      say(cid, e instanceof ApiError ? t(mapProjectError(e).key as never, mapProjectError(e).vars) : t("pj.ex.failed", { msg: (e as Error).message }));
    } finally {
      setBusy(null);
    }
  }

  async function remove(cid: string, kind: "positive" | "negative", key: string) {
    const cur = project.class_examples[cid] ?? { positive: [], negative: [] };
    const next = { ...project.class_examples, [cid]: { ...cur, [kind]: cur[kind].filter((k) => k !== key) } };
    setBusy(`${cid}/${kind}`);
    try {
      onProject(await api.patchProject(project.project_id, { class_examples: next, expected_config_version: project.config_version }));
      say(cid, null);
    } catch (e) {
      if (e instanceof ApiError) say(cid, t(mapProjectError(e).key as never, mapProjectError(e).vars));
    } finally {
      setBusy(null);
    }
  }

  const thumb = (key: string, n: number, name: string) => {
    const src = previews[key] ?? (DEMO_PREVIEW ? `/api/__dev/uploads/media/${key}` : null);
    return src
      // eslint-disable-next-line @next/next/no-img-element -- local object URL or demo sink
      ? <img src={src} alt={name} className="ex-img" onError={(e) => { (e.currentTarget as HTMLImageElement).style.display = "none"; }} />
      : <span className="ex-stored">{t("pj.ex.stored", { n })}</span>;
  };

  return (
    <div>
      <p className="muted small">{t("pj.ex.help")}</p>
      {project.classes.length === 0 && <p className="muted">{t("pj.ex.none")}</p>}
      <div className="ex-grid">
        {project.classes.map((c) => {
          const name = lang === "es" ? c.label_es : c.label_en;
          const ex = project.class_examples[c.id] ?? { positive: [], negative: [] };
          return (
            <article key={c.id} className="ex-card" data-testid={`ex-${c.id}`}>
              <h3><span className="cls-dot" style={{ background: c.color }} aria-hidden="true" /> {name}</h3>
              {(["positive", "negative"] as const).map((kind) => {
                const label = t(kind === "positive" ? "pj.ex.yes" : "pj.ex.no", { cls: name });
                const list = ex[kind];
                const full = list.length >= MAX_EXAMPLES;
                return (
                  <div key={kind} className={`ex-kind ${kind}`}>
                    <div className="ex-cap">{label} <span className="muted small">({list.length}/{MAX_EXAMPLES})</span></div>
                    <div className="ex-row">
                      {list.map((k, n) => (
                        <figure key={k} className="ex-fig" data-testid={`ex-item-${c.id}-${kind}`}>
                          {thumb(k, n + 1, label)}
                          <button type="button" className="link-btn" disabled={busy !== null} onClick={() => remove(c.id, kind, k)} aria-label={`${t("pj.ex.removeNamed", { n: n + 1 })}: ${label}`}>
                            {t("pj.ex.remove")}
                          </button>
                        </figure>
                      ))}
                      {list.length === 0 && <span className="muted small">{t("pj.ex.none")}</span>}
                    </div>
                    <label className={`btn small file-btn ${full || busy !== null ? "disabled" : ""}`}>
                      {busy === `${c.id}/${kind}` ? t("pj.ex.uploading") : full ? t("pj.ex.full") : t("pj.ex.add")}
                      <input type="file" accept="image/jpeg,image/png,image/webp" className="sr-only" disabled={full || busy !== null} data-testid={`ex-file-${c.id}-${kind}`}
                        aria-label={`${t("pj.ex.add")}: ${label}`}
                        onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) void add(c.id, kind, f); }} />
                    </label>
                  </div>
                );
              })}
              {msg[c.id] && <p role="alert" className="err-text" data-testid={`ex-err-${c.id}`}>{msg[c.id]}</p>}
            </article>
          );
        })}
      </div>
    </div>
  );
}
