"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useApp } from "@/components/AppProvider";
import type { MsgKey } from "@/lib/i18n";
import { KEYS, lsSet } from "@/lib/storage";
import { Practice } from "./Practice";
import s from "./onboarding.module.css";

/** v0: same default as the home screen (the API does not expose the project's trial_size). */
const TRIAL_SIZE = Number(process.env.NEXT_PUBLIC_TRIAL_SIZE || 100);

const STEPS = ["welcome", "label", "quality", "signal", "privacy", "done"] as const;
type Step = (typeof STEPS)[number];

const TITLES: Record<Step, MsgKey> = {
  welcome: "obWelcomeTitle", label: "obLabelTitle", quality: "obQualityTitle",
  signal: "obSignalTitle", privacy: "obPrivacyTitle", done: "obDoneTitle",
};

const ICONS: Record<Step, ReactNode> = {
  welcome: <><path d="M12 20.5v-8.5" /><path d="M12 12c0-4.2 2.9-6.6 7.5-6.6 0 4.2-2.9 6.6-7.5 6.6z" /><path d="M12 14.5c0-3.4-2.4-5.5-6.5-5.5 0 3.4 2.4 5.5 6.5 5.5z" /></>,
  label: <><rect x="4.5" y="6" width="15" height="12" rx="1.5" strokeDasharray="3 2.2" /><path d="M4.5 6l3-1M19.5 18l-3 1" /></>,
  quality: <><path d="M12 3.5l7 2.8v5.2c0 4.3-3 7.4-7 9-4-1.6-7-4.7-7-9V6.3z" /><path d="M8.8 12.2l2.2 2.2 4.4-4.6" /></>,
  signal: <><path d="M5 18v-2M9.5 18v-5M14 18V9.5M18.5 18V6" /><path d="M3.5 20.5h17" /></>,
  privacy: <><rect x="5" y="10.5" width="14" height="10" rx="2" /><path d="M8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5" /><path d="M12 14.5v2.5" /></>,
  done: <path d="M5.5 12.5l4.2 4.2 8.8-9.2" />,
};

function Bullets({ keys }: { keys: MsgKey[] }) {
  const { t } = useApp();
  return (
    <ul className={s.bullets}>
      {keys.map((k) => <li key={k}>{t(k)}</li>)}
    </ul>
  );
}

export default function Onboarding() {
  const { t, workerId } = useApp();
  const router = useRouter();
  const [i, setI] = useState(0);
  const head = useRef<HTMLHeadingElement>(null);
  const firstRender = useRef(true);
  const step = STEPS[i];
  const last = i === STEPS.length - 1;

  useEffect(() => { if (!workerId) router.replace("/signin"); }, [workerId, router]);
  // On every step change, start at the top and move focus to the new heading (screen readers announce it).
  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; return; }
    window.scrollTo(0, 0);
    head.current?.focus();
  }, [i]);

  if (!workerId) return null;

  const finish = () => {
    lsSet(KEYS.onboarded(workerId), new Date().toISOString());
    router.push("/home");
  };

  return (
    <div className={s.page} data-testid="onboarding" data-step={i + 1}>
      <div className={s.top}>
        <p className={s.stepOf}>{t("obStepOf", { n: i + 1, total: STEPS.length })}</p>
        <ol className={s.dots} aria-label={t("obProgress")} data-testid="onboarding-dots">
          {STEPS.map((k, n) => (
            <li key={k} aria-current={n === i ? "step" : undefined}
              className={`${s.dot} ${n < i ? s.dotDone : ""} ${n === i ? s.dotOn : ""}`}>
              <span className="sr-only">{t(TITLES[k])}</span>
            </li>
          ))}
        </ol>
        <Link href="/home" className={s.exit} data-testid="onboarding-exit">{t("obExit")}</Link>
      </div>

      <section className={`card ${s.card}`} aria-labelledby="ob-step-title" data-testid="onboarding-step">
        <span className={`${s.icon} ${last ? s.iconDone : ""}`} aria-hidden="true">
          <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">{ICONS[step]}</svg>
        </span>
        <h1 id="ob-step-title" ref={head} tabIndex={-1} className={s.title}>{t(TITLES[step])}</h1>

        {step === "welcome" && (
          <>
            <p className={s.lead}>{t("obWelcomeBody")}</p>
            <Bullets keys={["obWelcome1", "obWelcome2", "obWelcome3"]} />
          </>
        )}

        {step === "label" && (
          <>
            <ol className={s.steps}>
              {(["obLabel1", "obLabel2", "obLabel3"] as MsgKey[]).map((k) => <li key={k}>{t(k)}</li>)}
            </ol>
            <Practice />
          </>
        )}

        {step === "quality" && (
          <>
            <p className={s.lead}>{t("obQualityIntro")}</p>
            <dl className={s.points}>
              {([
                ["obTrialTitle", "obTrialBody"], ["obSpotTitle", "obSpotBody"],
                ["obBlindTitle", "obBlindBody"], ["obProbTitle", "obProbBody"],
              ] as [MsgKey, MsgKey][]).map(([h, b]) => (
                <div key={h} className={s.point}>
                  <dt>{t(h, { total: TRIAL_SIZE })}</dt>
                  <dd>{t(b, { total: TRIAL_SIZE })}</dd>
                </div>
              ))}
            </dl>
            <p className={s.note}>{t("obQualityOutro")}</p>
          </>
        )}

        {step === "signal" && <Bullets keys={["obSignal1", "obSignal2", "obSignal3", "obSignal4"]} />}

        {step === "privacy" && <Bullets keys={["obPrivacy1", "obPrivacy2", "obPrivacy3"]} />}

        {step === "done" && <p className={s.lead}>{t("obDoneBody")}</p>}
      </section>

      <div className={s.nav}>
        {i > 0 ? (
          <button type="button" className="btn btn-ghost" onClick={() => setI(i - 1)} data-testid="onboarding-back">
            {t("obBack")}
          </button>
        ) : <span aria-hidden="true" />}
        {last ? (
          <button type="button" className="btn" onClick={finish} data-testid="onboarding-finish">{t("startLabeling")}</button>
        ) : (
          <button type="button" className="btn" onClick={() => setI(i + 1)} data-testid="onboarding-next">{t("obNext")}</button>
        )}
      </div>
    </div>
  );
}
