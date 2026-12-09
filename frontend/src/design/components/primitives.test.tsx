import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { ConfirmDialog, MarkdownView } from './index';

describe('design/components Tactical Editorial primitives', () => {
  it('ConfirmDialog asks explicit confirmation and cancels cleanly', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onClose = vi.fn();

    render(
      <ConfirmDialog
        open
        title="Отменить задачу"
        description="Действие нельзя отменить."
        confirmLabel="Отменить задачу"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    expect(screen.getByText('Действие нельзя отменить.')).toBeInTheDocument();
    await user.click(screen.getByTestId('confirm-dialog-confirm'));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    await user.click(screen.getByTestId('confirm-dialog-cancel'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('MarkdownView renders GFM safely, blocks javascript: URLs, and includes copy button', () => {
    const md = [
      'Ссылка [документация](https://example.com/docs) и [опасно](javascript:alert(1)).',
      '',
      '<script>window.__xss = true;</script>',
      '',
      '```ts',
      'const x = 42;',
      '```',
    ].join('\n');

    const { container } = render(<MarkdownView content={md} />);
    const goodLink = screen.getByRole('link', { name: 'документация' });
    expect(goodLink).toHaveAttribute('href', 'https://example.com/docs');
    expect(screen.queryByRole('link', { name: 'опасно' })).toBeNull();
    expect(screen.getByText('опасно')).toBeInTheDocument();
    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByRole('button', { name: 'Копировать' })).toBeInTheDocument();
  });
});
