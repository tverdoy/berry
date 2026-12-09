import { createContext, useContext } from 'react';

/**
 * Тема интерфейса (спека `design-language`): светлая, тёмная и системная.
 *
 * Выбор — несекретное предпочтение в localStorage (`berry.theme`); ранний скрипт
 * в index.html применяет его до первой отрисовки, здесь — переключение без перезагрузки.
 */

export type ThemeMode = 'light' | 'dark' | 'system';

export const THEME_STORAGE_KEY = 'berry.theme';

export interface ThemeApi {
  mode: ThemeMode;
  resolved: 'light' | 'dark';
  setMode: (mode: ThemeMode) => void;
}

export const ThemeContext = createContext<ThemeApi>({
  mode: 'system',
  resolved: 'light',
  setMode: () => undefined,
});

export function useTheme(): ThemeApi {
  return useContext(ThemeContext);
}

export const THEME_LABELS: Record<ThemeMode, string> = {
  light: 'Светлая',
  dark: 'Тёмная',
  system: 'Системная',
};
