import { createContext, useContext } from 'react';
import type { ReactNode } from 'react';

export type ToastTone = 'neutral' | 'success' | 'error' | 'waiting';

export interface ToastInput {
  title: ReactNode;
  description?: ReactNode;
  tone?: ToastTone;
}

export interface ToastApi {
  show: (toast: ToastInput) => void;
}

export const ToastContext = createContext<ToastApi>({ show: () => undefined });

/** Доступ к тостам из компонентов. */
export function useToast(): ToastApi {
  return useContext(ToastContext);
}
