import type { ComponentPropsWithoutRef, ReactNode } from 'react';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { safeExternalUrl } from '../../domain/url';
import { CopyButton } from './CopyButton';

export interface MarkdownViewProps {
  content: string;
  className?: string;
}

/**
 * Безопасный AST-рендерер Markdown (`react-markdown` + `remark-gfm`, D13).
 *
 * Сырой HTML не исполняется, внешние ссылки фильтруются через `safeExternalUrl`
 * (строго `http:`/`https:`), а блоки кода снабжены кнопкой копирования.
 */
export function MarkdownView({ content, className }: MarkdownViewProps) {
  return (
    <div className={className ? `bd-markdown ${className}` : 'bd-markdown'}>
      <Markdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children, ...rest }) => {
            const safe = safeExternalUrl(href);
            if (!safe) {
              return <span className="bd-markdown__unsafe-link">{children}</span>;
            }
            return (
              <a href={safe} target="_blank" rel="noopener noreferrer" {...rest}>
                {children}
              </a>
            );
          },
          pre: ({ children }) => <CodeBlockPre>{children}</CodeBlockPre>,
        }}
      >
        {content}
      </Markdown>
    </div>
  );
}

function CodeBlockPre({ children }: { children?: ReactNode }) {
  const codeText = extractText(children);
  return (
    <div className="bd-markdown__code-block">
      {codeText ? (
        <div className="bd-markdown__code-actions">
          <CopyButton value={codeText} label="Копировать" />
        </div>
      ) : null}
      <pre className="bd-markdown__pre">{children}</pre>
    </div>
  );
}

function extractText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') {
    return String(node);
  }
  if (Array.isArray(node)) {
    return node.map(extractText).join('');
  }
  if (node && typeof node === 'object' && 'props' in node) {
    const props = (node as { props?: ComponentPropsWithoutRef<'code'> }).props;
    return extractText(props?.children);
  }
  return '';
}
