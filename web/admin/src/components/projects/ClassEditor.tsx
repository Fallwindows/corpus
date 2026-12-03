"use client";
import { useI18n } from "@/lib/i18n";
import { HEX_RE, nextColor, PALETTE, slugifyClassId, type FormClass, type FormErrors } from "@/lib/projects";

/** Class list: id, EN/ES names, color (accessible palette + custom), reorder, remove. Saved ids are read-only. */
export function ClassEditor({
  classes, onChange, errors, flash,
}: { classes: FormClass[]; onChange: (c: FormClass[]) => void; errors: FormErrors; flash?: string | null }) {
  const { t } = useI18n();
  const set = (i: number, patch: Partial<FormClass>) => onChange(classes.map((c, j) => (j === i ? { ...c, ...patch } : c)));
  const move = (i: number, d: -1 | 1) => {
    const j = i + d;
    if (j < 0 || j >= classes.length) return;
    const next = [...classes];
    [next[i], next[j]] = [next[j], next[i]];
    onChange(next);
  };
  const add = () => onChange([...classes, { id: "", label_en: "", label_es: "", color: nextColor(classes.map((c) => c.color)), saved: false }]);

  return (
    <div>
      <ol className="cls-list" data-testid="class-list">
        {classes.map((c, i) => {
          const err = errors.classRows[i];
          const name = c.label_en || c.id || t("pj.class.row", { n: i + 1 });
          return (
            <li key={i} className={`cls-row ${flash === c.id ? "flash" : ""}`} data-testid={`class-row-${i}`}>
              <div className="cls-grid">
                <label className="fld">
                  <span>{t("pj.class.id")} <span className="badge-mini">{t(c.saved ? "pj.class.saved" : "pj.class.new")}</span></span>
                  <input className="mono" value={c.id} readOnly={c.saved} spellCheck={false} aria-invalid={!!err} data-testid={`class-id-${i}`}
                    onChange={(e) => set(i, { id: e.target.value.trim() })} />
                </label>
                <label className="fld">
                  <span>{t("pj.class.en")}</span>
                  <input value={c.label_en} aria-invalid={!!err} data-testid={`class-en-${i}`}
                    onChange={(e) => {
                      const v = e.target.value;
                      const auto = !c.saved && (c.id === "" || c.id === slugifyClassId(c.label_en));
                      set(i, { label_en: v, ...(auto ? { id: slugifyClassId(v) } : {}) });
                    }} />
                </label>
                <label className="fld">
                  <span>{t("pj.class.es")}</span>
                  <input value={c.label_es} aria-invalid={!!err} data-testid={`class-es-${i}`} onChange={(e) => set(i, { label_es: e.target.value })} />
                </label>
                <fieldset className="fld colors">
                  <legend>{t("pj.class.color")}</legend>
                  <div className="swatches">
                    {PALETTE.map((p) => (
                      <button key={p} type="button" className="swatch" style={{ background: p }} aria-pressed={c.color.toLowerCase() === p}
                        aria-label={`${t("pj.class.pickColor", { cls: name })} ${p}`} title={p} onClick={() => set(i, { color: p })} />
                    ))}
                    <input type="color" className="swatch-custom" value={HEX_RE.test(c.color) ? c.color : "#000000"} aria-label={`${t("pj.class.customColor")}: ${name}`}
                      onChange={(e) => set(i, { color: e.target.value })} />
                  </div>
                </fieldset>
              </div>
              <div className="cls-tools">
                <span className="cls-dot" style={{ background: c.color }} aria-hidden="true" />
                <button type="button" className="btn small" onClick={() => move(i, -1)} disabled={i === 0} aria-label={`${t("pj.class.up")}: ${name}`}>↑</button>
                <button type="button" className="btn small" onClick={() => move(i, 1)} disabled={i === classes.length - 1} aria-label={`${t("pj.class.down")}: ${name}`}>↓</button>
                <button type="button" className="btn small" onClick={() => onChange(classes.filter((_, j) => j !== i))} aria-label={t("pj.class.removeNamed", { cls: name })} data-testid={`class-remove-${i}`}>
                  {t("pj.class.remove")}
                </button>
              </div>
              {err && <p role="alert" className="err-text">{t(err as never)}</p>}
            </li>
          );
        })}
      </ol>
      <button type="button" className="btn" onClick={add} data-testid="class-add">{t("pj.addClass")}</button>
    </div>
  );
}
