import { createContext, useContext, useEffect } from 'react';

import type { GlyphName } from '../../design/glyphs';

/**
 * Реестр команд, палитра и хоткеи (спека `app-shell`, design.md D6).
 *
 * Команды регистрируют каркас и оболочка проекта; палитра `⌘K` ищет по ним,
 * хоткеи запускают их напрямую. Одиночные клавиши и последовательности (`g b`)
 * не срабатывают при вводе текста в поле.
 */

export type CommandGroup = 'Перейти' | 'Проект' | 'Workspace' | 'Действия';

export interface Hotkey {
  /** Клавиша в нижнем регистре (`k`, `b`, `\\`, `?`). */
  key: string;
  /** ⌘ на macOS или Ctrl на других платформах. */
  mod?: boolean;
  shift?: boolean;
  /** Префикс последовательности: `g` для `g b`. */
  prefix?: string;
}

export interface Command {
  id: string;
  title: string;
  group: CommandGroup;
  glyph?: GlyphName;
  /** Дополнительные слова для поиска. */
  keywords?: string;
  /** Подсказка справа: текущий раздел, счётчик. */
  hint?: string;
  hotkey?: Hotkey;
  /** Команда не показывается в палитре, только хоткеем. */
  hidden?: boolean;
  run: () => void;
}

export interface CommandsApi {
  register: (source: string, commands: Command[]) => void;
  unregister: (source: string) => void;
  commands: Command[];
  paletteOpen: boolean;
  setPaletteOpen: (open: boolean) => void;
  helpOpen: boolean;
  setHelpOpen: (open: boolean) => void;
}

export const CommandsContext = createContext<CommandsApi | null>(null);

export const IS_MAC =
  typeof navigator !== 'undefined' &&
  /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent);

/** Подпись клавиши-модификатора для текущей платформы. */
export const MOD_LABEL = IS_MAC ? '⌘' : 'Ctrl';

/** Клавиши хоткея для отображения. */
export function hotkeyKeys(hotkey: Hotkey): string[] {
  const keys: string[] = [];
  if (hotkey.prefix) {
    keys.push(hotkey.prefix.toUpperCase());
  }
  if (hotkey.mod) {
    keys.push(MOD_LABEL);
  }
  if (hotkey.shift) {
    keys.push('⇧');
  }
  keys.push(hotkey.key.length === 1 ? hotkey.key.toUpperCase() : hotkey.key);
  return keys;
}

/** Фокус в поле ввода: одиночные хоткеи не срабатывают. */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  const tag = target.tagName;
  return (
    tag === 'INPUT' ||
    tag === 'TEXTAREA' ||
    tag === 'SELECT' ||
    target.isContentEditable ||
    target.getAttribute('role') === 'textbox'
  );
}

/** Нажатие совпадает с хоткеем. */
export function matchesHotkey(event: KeyboardEvent, hotkey: Hotkey): boolean {
  const mod = event.metaKey || event.ctrlKey;
  if (Boolean(hotkey.mod) !== mod) {
    return false;
  }
  if (hotkey.shift !== undefined && hotkey.shift !== event.shiftKey) {
    return false;
  }
  return event.key.toLowerCase() === hotkey.key.toLowerCase();
}

export function useCommands(): CommandsApi {
  const context = useContext(CommandsContext);
  if (!context) {
    throw new Error('useCommands вызывается вне CommandsProvider');
  }
  return context;
}

/** Регистрирует команды источника на время жизни компонента. */
export function useRegisterCommands(source: string, commands: Command[]): void {
  const { register, unregister } = useCommands();
  useEffect(() => {
    register(source, commands);
  }, [register, source, commands]);
  useEffect(() => () => unregister(source), [unregister, source]);
}

/**
 * Нечёткое совпадение по подпоследовательности: очки выше за начало слова
 * и подряд идущие символы. null — нет совпадения.
 */
export function fuzzyScore(query: string, text: string): number | null {
  const q = query.trim().toLowerCase();
  if (!q) {
    return 0;
  }
  const t = text.toLowerCase();
  const direct = t.indexOf(q);
  if (direct >= 0) {
    return 1000 - direct;
  }
  let score = 0;
  let position = 0;
  let previous = -2;
  for (const char of q) {
    if (char === ' ') continue;
    const index = t.indexOf(char, position);
    if (index < 0) {
      return null;
    }
    score += index === previous + 1 ? 8 : 1;
    if (index === 0 || t[index - 1] === ' ') {
      score += 4;
    }
    previous = index;
    position = index + 1;
  }
  return score;
}
