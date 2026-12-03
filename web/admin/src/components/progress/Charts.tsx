"use client";
// Small accessible charts for the Progress page: plain SVG and CSS bars, no chart library. Each one is announced as one
// image with a text summary, every bar is labelled in words (never colour alone), and every chart has a table behind a toggle.
import { useId, useState, type ReactNode } from "react";
import { DataTable, type Column } from "@/components/DataTable";
import { useI18n, type Key } from "@/lib/i18n";
import {
  barPct, columnBars, dayLabel, stateRows, totalLabels, withClassesText,
  type ClassDisagreement, type ProgressDay, type TaskState,
} from "@/lib/progress";

/** A chart with its summary (the image's accessible name) and a "Show as table" toggle for the table equivalent. */
function ChartFrame({ title, summary, table, children, testid }: { title: string; summary: string; table: ReactNode; children: ReactNode; testid: string }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <figure className="chart" data-testid={testid}>
      <figcaption className="chart-head">
        <h4>{title}</h4>
        <button type="button" className="btn small-btn" aria-expanded={open} aria-controls={id} onClick={() => setOpen((o) => !o)} data-testid={`${testid}-toggle`}>
          {open ? t("pg.table.hide") : t("pg.table.show")}
        </button>
      </figcaption>
      <div role="img" aria-label={summary} className="chart-visual">{children}</div>
      <div id={id} hidden={!open} data-testid={`${testid}-table`}>{open && table}</div>
    </figure>
  );
}

export function StateChart({ tasks, testid }: { tasks: Record<string, number>; testid: string }) {
  const { t } = useI18n();
  const rows = stateRows(tasks);
  const all = stateRows(tasks, true);
  const max = Math.max(0, ...rows.map((r) => r.count));
  const name = (s: TaskState) => t(`ps.${s}` as Key);
  const summary = rows.length ? t("pg.summary.states", { list: rows.map((r) => `${name(r.state)} ${r.count}`).join(", ") }) : t("pg.summary.noTasks");
  const cols: Column<{ state: TaskState; count: number }>[] = [
    { id: "state", header: t("pg.col.state"), value: (r) => name(r.state) },
    { id: "count", header: t("pg.col.tasks"), value: (r) => r.count, numeric: true },
  ];
  return (
    <ChartFrame title={t("pg.states")} summary={summary} testid={testid}
      table={<DataTable caption={t("pg.states")} columns={cols} rows={all} rowKey={(r) => r.state} empty={t("pg.summary.noTasks")} />}>
      {rows.length === 0 ? <p className="muted small">{t("pg.summary.noTasks")}</p> : (
        <ul className="hbars">
          {rows.map((r) => (
            <li key={r.state} className={`hbar st-${r.state}`}>
              <span className="hbar-label">{name(r.state)}</span>
              <span className="hbar-track"><span className="hbar-fill" style={{ width: `${barPct(r.count, max)}%` }} /></span>
              <span className="hbar-n">{r.count}</span>
            </li>
          ))}
        </ul>
      )}
    </ChartFrame>
  );
}

const W = 320, H = 110;

export function DayChart({ days, testid }: { days: ProgressDay[]; testid: string }) {
  const { t, lang } = useI18n();
  const { bars, top } = columnBars(days, W, H);
  const total = totalLabels(days);
  const best = days.reduce((a, d) => (d.labels > a.labels ? d : a), days[0] ?? { day: "", labels: 0 });
  const summary = t("pg.summary.perDay", { n: days.length, total, max: best.labels, day: best.day ? dayLabel(best.day, lang) : "—" });
  const cols: Column<ProgressDay>[] = [
    { id: "day", header: t("pg.col.day"), value: (d) => d.day },
    { id: "labels", header: t("pg.col.labels"), value: (d) => d.labels, numeric: true },
  ];
  return (
    <ChartFrame title={t("pg.perDay")} summary={summary} testid={testid}
      table={<DataTable caption={t("pg.perDay")} columns={cols} rows={days} rowKey={(d) => d.day} empty={t("pg.summary.noTasks")} />}>
      <p className="muted small chart-total">{t("pg.perDay.total", { n: total, days: days.length })}</p>
      <svg viewBox={`0 0 ${W} ${H + 22}`} className="daychart" focusable="false" aria-hidden="true">
        <line x1="0" y1={H} x2={W} y2={H} className="axis" />
        <text x="0" y="9" className="tick">{top}</text>
        {bars.map((b) => (
          <g key={b.label}>
            <title>{`${dayLabel(b.label, lang)}: ${b.value}`}</title>
            <rect x={b.x} y={b.y} width={b.w} height={b.h} className="col" />
            {b.value === 0 && <rect x={b.x} y={H - 2} width={b.w} height="2" className="zero" />}
          </g>
        ))}
        {days.length > 0 && <>
          <text x="0" y={H + 14} className="tick">{dayLabel(days[0].day, lang)}</text>
          <text x={W} y={H + 14} textAnchor="end" className="tick">{dayLabel(days[days.length - 1].day, lang)}</text>
        </>}
      </svg>
    </ChartFrame>
  );
}

export function DisagreementChart({ rows, sample, testid }: { rows: ClassDisagreement[]; sample: number; testid: string }) {
  const { t } = useI18n();
  const max = Math.max(0, ...rows.map((r) => r.count));
  const summary = rows.length ? t("pg.summary.dis", { list: rows.map((r) => `${r.class_id} ${r.count}, ${t("pg.dis.with", { list: withClassesText(r.with_classes) })}`).join("; ") }) : t("pg.dis.none");
  const cols: Column<ClassDisagreement>[] = [
    { id: "cls", header: t("pg.col.class"), value: (r) => r.class_id },
    { id: "n", header: t("pg.col.count"), value: (r) => r.count, numeric: true },
    { id: "with", header: t("pg.col.with"), value: (r) => withClassesText(r.with_classes) || "—" },
  ];
  return (
    <ChartFrame title={t("pg.dis")} summary={summary} testid={testid}
      table={<DataTable caption={t("pg.dis")} columns={cols} rows={rows} rowKey={(r) => r.class_id} empty={t("pg.dis.none")} />}>
      {rows.length === 0 ? <p className="muted small">{t("pg.dis.none")}</p> : (
        <>
          <ul className="hbars">
            {rows.map((r) => (
              <li key={r.class_id} className="hbar dis">
                <span className="hbar-label"><b>{r.class_id}</b></span>
                <span className="hbar-track"><span className="hbar-fill" style={{ width: `${barPct(r.count, max)}%` }} /></span>
                <span className="hbar-n">{r.count}</span>
                <span className="hbar-with muted small">{t("pg.dis.with", { list: withClassesText(r.with_classes) })}</span>
              </li>
            ))}
          </ul>
          <p className="muted small">{t("pg.dis.sample", { n: sample })}</p>
        </>
      )}
    </ChartFrame>
  );
}
