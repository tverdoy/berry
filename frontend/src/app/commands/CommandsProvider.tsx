import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';

import { CommandsContext, isTypingTarget, matchesHotkey } from './commands-context';
import type { Command, CommandsApi } from './commands-context';

/** Провайдер реестра команд, палитры и хоткеев (спека `app-shell`). */
export function CommandsProvider({ children }: { children: ReactNode }) {
  const [sources, setSources] = useState<Record<string, Command[]>>({});
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const prefixRef = useRef<{ key: string; at: number } | null>(null);

  const register = useCallback((source: string, commands: Command[]) => {
    setSources((current) => ({ ...current, [source]: commands }));
  }, []);

  const unregister = useCallback((source: string) => {
    setSources((current) => {
      if (!(source in current)) {
        return current;
      }
      const next = { ...current };
      delete next[source];
      return next;
    });
  }, []);

  const commands = useMemo(() => Object.values(sources).flat(), [sources]);
  const commandsRef = useRef(commands);
  commandsRef.current = commands;

  useEffect(() => {
    const handle = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing) {
        return;
      }
      // Палитра открывается и закрывается из любого места, даже из поля ввода.
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setPaletteOpen((open) => !open);
        return;
      }
      const typing = isTypingTarget(event.target);
      const now = Date.now();
      const prefix =
        prefixRef.current && now - prefixRef.current.at < 1200 ? prefixRef.current : null;

      for (const command of commandsRef.current) {
        const hotkey = command.hotkey;
        if (!hotkey) continue;
        // Одиночные клавиши и последовательности не мешают вводу текста.
        if (typing && !hotkey.mod) continue;
        if (hotkey.prefix) {
          if (prefix?.key === hotkey.prefix && !event.metaKey && !event.ctrlKey) {
            if (event.key.toLowerCase() === hotkey.key) {
              event.preventDefault();
              prefixRef.current = null;
              command.run();
              return;
            }
          }
          continue;
        }
        if (matchesHotkey(event, hotkey)) {
          event.preventDefault();
          prefixRef.current = null;
          command.run();
          return;
        }
      }

      if (!typing && !event.metaKey && !event.ctrlKey && !event.altKey) {
        if (event.key === '?') {
          event.preventDefault();
          setHelpOpen(true);
          return;
        }
        const isPrefix = commandsRef.current.some(
          (command) => command.hotkey?.prefix === event.key,
        );
        prefixRef.current = isPrefix ? { key: event.key, at: now } : null;
      }
    };
    window.addEventListener('keydown', handle);
    return () => window.removeEventListener('keydown', handle);
  }, []);

  const value = useMemo<CommandsApi>(
    () => ({
      register,
      unregister,
      commands,
      paletteOpen,
      setPaletteOpen,
      helpOpen,
      setHelpOpen,
    }),
    [register, unregister, commands, paletteOpen, helpOpen],
  );

  return <CommandsContext.Provider value={value}>{children}</CommandsContext.Provider>;
}
