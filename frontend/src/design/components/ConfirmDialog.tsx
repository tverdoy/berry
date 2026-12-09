import { Button } from './Button';
import { Dialog } from './Dialog';

export interface ConfirmDialogProps {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void | Promise<void>;
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  variant?: 'danger' | 'primary';
  busy?: boolean;
  testId?: string;
  confirmTestId?: string;
}

/**
 * Доступный диалог подтверждения разрушающих действий (WCAG AA, Escape + focus-trap, D13).
 *
 * Исключает случайное выполнение необратимых операций (отмена задачи, отзыв токена,
 * удаление проекта) по одиночному клику.
 */
export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  description,
  confirmLabel = 'Подтвердить',
  cancelLabel = 'Отмена',
  variant = 'danger',
  busy = false,
  testId = 'confirm-dialog',
  confirmTestId,
}: ConfirmDialogProps) {
  return (
    <Dialog
      open={open}
      onClose={busy ? () => {} : onClose}
      title={title}
      testId={testId}
      footer={
        <div className="bd-row">
          <Button
            variant="ghost"
            onClick={onClose}
            disabled={busy}
            data-testid={`${testId}-cancel`}
          >
            {cancelLabel}
          </Button>
          <Button
            variant={variant}
            loading={busy}
            onClick={() => void onConfirm()}
            data-testid={confirmTestId ?? `${testId}-confirm`}
          >
            {confirmLabel}
          </Button>
        </div>
      }
    >
      <p className="bd-confirm__text">{description}</p>
    </Dialog>
  );
}
