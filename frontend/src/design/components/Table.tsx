import type { ReactNode } from 'react';

export interface TableProps {
  headers: ReactNode[];
  caption?: string;
  empty?: ReactNode;
  children?: ReactNode;
}

/** Таблица дизайн-системы: заголовки фиксированы, строки задаёт потребитель. */
export function Table({ headers, caption, empty, children }: TableProps) {
  const hasRows = Array.isArray(children) ? children.length > 0 : Boolean(children);

  return (
    <div className="bd-table-wrap">
      <table className="bd-table">
        {caption ? <caption>{caption}</caption> : null}
        <thead>
          <tr>
            {headers.map((header, index) => (
              <th key={index} scope="col">
                {header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {hasRows ? (
            children
          ) : (
            <tr>
              <td className="bd-table__empty" colSpan={headers.length}>
                {empty ?? 'Нет данных'}
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
