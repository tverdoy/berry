import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

import { Dialog, Glyph, Kbd, LiquidGlass } from '../../design/components';
import { MOD_LABEL, fuzzyScore, hotkeyKeys, useCommands } from './commands-context';
import type { Command, CommandGroup } from './commands-context';
import './command-palette.css';

const GROUP_ORDER: CommandGroup[] = ['Проект', 'Перейти', 'Workspace', 'Действия'];

/**
 * Палитра команд `⌘K` (спека `app-shell`): нечёткий поиск по командам, управление
 * стрелками и Enter, закрытие по `Escape` с возвратом фокуса.
 */
export function CommandPalette() {
  const { commands, paletteOpen, setPaletteOpen } = useCommands();
  if (!paletteOpen) {
    return null;
  }
  return <PaletteView commands={commands} onClose={() => setPaletteOpen(false)} />;
}

function PaletteView({ commands, onClose }: { commands: Command[]; onClose: () => void }) {
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const listId = useId();
  const previousFocus = useRef<HTMLElement | null>(
    document.activeElement instanceof HTMLElement ? document.activeElement : null,
  );

  useEffect(() => {
    inputRef.current?.focus();
    const previous = previousFocus.current;
    return () => {
      previous?.focus();
    };
  }, []);

  const results = useMemo(() => {
    const visible = commands.filter((command) => !command.hidden);
    const scored = visible
      .map((command) => ({
        command,
        score: fuzzyScore(query, `${command.title} ${command.keywords ?? ''} ${command.group}`),
      }))
      .filter((item): item is { command: Command; score: number } => item.score !== null);
    if (query.trim()) {
      scored.sort((a, b) => b.score - a.score);
      return scored.map((item) => item.command);
    }
    return GROUP_ORDER.flatMap((group) =>
      scored.filter((item) => item.command.group === group).map((item) => item.command),
    );
  }, [commands, query]);

  useEffect(() => {
    setActive(0);
  }, [query]);

  useEffect(() => {
    const node = listRef.current?.querySelector<HTMLElement>(`[data-index="${active}"]`);
    node?.scrollIntoView({ block: 'nearest' });
  }, [active]);

  const run = (command: Command | undefined) => {
    if (!command) return;
    onClose();
    // Команда запускается после закрытия: фокус не возвращается на старый элемент поверх перехода.
    window.setTimeout(() => command.run(), 0);
  };

  const handleKey = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive((index) => (results.length ? (index + 1) % results.length : 0));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive((index) => (results.length ? (index - 1 + results.length) % results.length : 0));
    } else if (event.key === 'Enter') {
      event.preventDefault();
      run(results[active]);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    } else if (event.key === 'Tab') {
      event.preventDefault();
    }
  };

  let lastGroup: CommandGroup | null = null;

  return createPortal(
    <div
      className="bd-overlay"
      data-liquid-ignore=""
      onMouseDown={(event) => event.target === event.currentTarget && onClose()}
    >
      <LiquidGlass
        preset="overlay"
        zIndex={50}
        className="palette"
        role="dialog"
        aria-modal="true"
        aria-label="Палитра команд"
        data-testid="command-palette"
      >
        <div className="palette__search">
          <Glyph name="search" size="sm" />
          <input
            ref={inputRef}
            className="palette__input"
            type="text"
            role="combobox"
            aria-expanded="true"
            aria-controls={listId}
            aria-activedescendant={results[active] ? `${listId}-${active}` : undefined}
            aria-label="Команда или раздел"
            placeholder="Перейти к разделу, поверхности или действию…"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={handleKey}
            autoComplete="off"
            spellCheck={false}
          />
          <Kbd keys={['Esc']} />
        </div>
        <ul ref={listRef} id={listId} className="palette__list" role="listbox" aria-label="Команды">
          {results.length === 0 ? (
            <li className="palette__empty" data-testid="command-palette-empty">
              Ничего не нашлось. Попробуйте другое слово.
            </li>
          ) : null}
          {results.map((command, index) => {
            const showGroup = !query.trim() && command.group !== lastGroup;
            lastGroup = command.group;
            return (
              <li key={command.id} role="presentation">
                {showGroup ? <div className="palette__group">{command.group}</div> : null}
                <div
                  id={`${listId}-${index}`}
                  role="option"
                  aria-selected={index === active}
                  data-index={index}
                  data-command={command.id}
                  className="palette__item"
                  onMouseMove={() => setActive(index)}
                  onMouseDown={(event) => {
                    event.preventDefault();
                    run(command);
                  }}
                >
                  <Glyph name={command.glyph ?? 'arrow'} size="sm" />
                  <span className="palette__title">{command.title}</span>
                  {command.hint ? <span className="palette__hint">{command.hint}</span> : null}
                  {command.hotkey ? <Kbd keys={hotkeyKeys(command.hotkey)} /> : null}
                </div>
              </li>
            );
          })}
        </ul>
        <footer className="palette__footer">
          <span>
            <Kbd keys={['↑', '↓']} /> выбор
          </span>
          <span>
            <Kbd keys={['↵']} /> открыть
          </span>
          <span>
            <Kbd keys={[MOD_LABEL, 'K']} /> закрыть
          </span>
        </footer>
      </LiquidGlass>
    </div>,
    document.body,
  );
}

/** Справка по хоткеям: открывается клавишей `?`. */
export function ShortcutsDialog() {
  const { commands, helpOpen, setHelpOpen } = useCommands();
  const withHotkeys = commands.filter((command) => command.hotkey);
  const rows: Array<{ id: string; title: string; keys: string[] }> = [
    { id: 'palette', title: 'Палитра команд', keys: [MOD_LABEL, 'K'] },
    ...withHotkeys.map((command) => ({
      id: command.id,
      title: command.title,
      keys: hotkeyKeys(command.hotkey!),
    })),
    { id: 'help', title: 'Справка по хоткеям', keys: ['?'] },
  ];
  return (
    <Dialog
      open={helpOpen}
      onClose={() => setHelpOpen(false)}
      title="Хоткеи"
      description="Одиночные клавиши не срабатывают, пока курсор в поле ввода."
      testId="shortcuts-dialog"
    >
      <ul className="shortcuts">
        {rows.map((row) => (
          <li key={row.id} className="shortcuts__row">
            <span>{row.title}</span>
            <Kbd keys={row.keys} />
          </li>
        ))}
      </ul>
    </Dialog>
  );
}
