"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { DEFAULT_PROJECT, useApp } from "@/components/AppProvider";
import { newIdempotencyKey } from "@/lib/outbox";
import { UUID_RE } from "@/lib/storage";

/** Workers seeded by web/labeler/dev/fake_api.py (dev convenience only). */
const DEV_WORKERS: [string, string][] = [
  ["11111111-1111-4111-8111-111111111111", "trial"],
  ["22222222-2222-4222-8222-222222222222", "standard"],
  ["33333333-3333-4333-8333-333333333333", "reviewer"],
  ["44444444-4444-4444-8444-444444444444", "probation"],
  ["55555555-5555-4555-8555-555555555555", "flagged"],
  ["66666666-6666-4666-8666-666666666666", "cut_off"],
  ["77777777-7777-4777-8777-777777777777", "trial_failed"],
];
const SHOW_DEV_WORKERS = process.env.NEXT_PUBLIC_SHOW_DEV_WORKERS !== "0";

export default function SignIn() {
  const { t, signIn, workerId, projectId } = useApp();
  const router = useRouter();
  const [id, setId] = useState(workerId ?? "");
  const [project, setProject] = useState(projectId || DEFAULT_PROJECT);
  const [touched, setTouched] = useState(false);
  const valid = UUID_RE.test(id.trim());
  const projectValid = UUID_RE.test(project.trim());

  const go = (w: string) => {
    signIn(w.trim().toLowerCase(), project.trim().toLowerCase());
    router.push("/home");
  };

  return (
    <div className="stack" style={{ maxWidth: 560, margin: "0 auto" }}>
      <div className="banner banner-warn" role="note">
        <strong>{t("devOnly")}</strong> — {t("devSignInNote")}
      </div>
      <h1>{t("devSignInTitle")}</h1>
      <p className="muted">{t("tagline")}</p>
      <form className="card stack" onSubmit={(e) => { e.preventDefault(); setTouched(true); if (valid && projectValid) go(id); }}>
        <label className="field">
          {t("workerId")}
          <input type="text" inputMode="text" autoComplete="off" autoCapitalize="none" spellCheck={false}
            value={id} onChange={(e) => setId(e.target.value)} onBlur={() => setTouched(true)}
            aria-invalid={touched && !valid} aria-describedby="wid-help" name="worker" data-testid="worker-input" />
          <span id="wid-help" className={touched && !valid ? "error small" : "muted small"}>
            {touched && !valid ? t("invalidUuid") : t("workerIdHelp")}
          </span>
        </label>
        <button type="button" className="btn btn-ghost" onClick={() => { setId(newIdempotencyKey()); setTouched(false); }}>
          {t("generate")}
        </button>
        <details>
          <summary className="small muted" style={{ cursor: "pointer", minHeight: 32 }}>{t("projectId")}</summary>
          <label className="field" style={{ marginTop: 8 }}>
            <span className="sr-only">{t("projectId")}</span>
            <input type="text" value={project} onChange={(e) => setProject(e.target.value)} spellCheck={false}
              aria-invalid={!projectValid} />
          </label>
        </details>
        <button type="submit" className="btn btn-big" data-testid="signin">{t("signIn")}</button>
      </form>

      {SHOW_DEV_WORKERS && (
        <section className="card stack" aria-labelledby="seeded">
          <h2 id="seeded" style={{ fontSize: "1rem" }}>{t("seededWorkers")}</h2>
          <div className="row">
            {DEV_WORKERS.map(([w, st]) => (
              <button key={w} type="button" className="btn btn-ghost" onClick={() => go(w)} data-testid={`dev-${st}`}>
                {t(`status_${st}` as Parameters<typeof t>[0])}
              </button>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
