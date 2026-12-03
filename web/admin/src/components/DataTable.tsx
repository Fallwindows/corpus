"use client";
import { useMemo, useState, type ReactNode } from "react";
import { sortRows, type SortDir } from "@/lib/util";

export interface Column<T> {
  id: string;
  header: string;
  /** value used for sorting (and default rendering) */
  value: (r: T) => string | number | boolean | null;
  render?: (r: T) => ReactNode;
  numeric?: boolean;
}

interface Props<T> {
  caption: string;
  columns: Column<T>[];
  rows: T[];
  rowKey: (r: T) => string;
  rowClass?: (r: T) => string | undefined;
  initialSort?: { col: string; dir: SortDir };
  empty: string;
}

/** Accessible sortable table: headers are real buttons (Tab + Enter/Space), aria-sort is set. */
export function DataTable<T>({ caption, columns, rows, rowKey, rowClass, initialSort, empty }: Props<T>) {
  const [sort, setSort] = useState(initialSort);
  const sorted = useMemo(() => {
    if (!sort) return rows;
    const col = columns.find((c) => c.id === sort.col);
    return col ? sortRows(rows, col.value, sort.dir) : rows;
  }, [rows, sort, columns]);

  const toggle = (id: string) =>
    setSort((s) => (s?.col === id ? { col: id, dir: s.dir === "asc" ? "desc" : "asc" } : { col: id, dir: "asc" }));

  return (
    <div className="table-wrap cards-sm" role="region" aria-label={caption} tabIndex={0}>
      <table className="data">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr>
            {columns.map((c) => {
              const active = sort?.col === c.id;
              return (
                <th
                  key={c.id}
                  scope="col"
                  className={c.numeric ? "num" : undefined}
                  aria-sort={active ? (sort!.dir === "asc" ? "ascending" : "descending") : "none"}
                >
                  <button type="button" className="th-btn" onClick={() => toggle(c.id)}>
                    {c.header}
                    <span aria-hidden="true" className="sort-ind">
                      {active ? (sort!.dir === "asc" ? "▲" : "▼") : "↕"}
                    </span>
                  </button>
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {sorted.length === 0 ? (
            <tr>
              <td colSpan={columns.length} className="empty" data-label="">
                {empty}
              </td>
            </tr>
          ) : (
            sorted.map((r) => (
              <tr key={rowKey(r)} className={rowClass?.(r)}>
                {columns.map((c) => {
                  const content = c.render ? c.render(r) : String(c.value(r) ?? "—");
                  return (
                    <td key={c.id} data-label={c.header} className={[c.numeric ? "num" : "", content === "—" ? "nil" : ""].filter(Boolean).join(" ") || undefined}>
                      {content}
                    </td>
                  );
                })}
              </tr>
            ))
          )}
        </tbody>
      </table>
    </div>
  );
}
