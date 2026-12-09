import type { GlyphName } from '../../design/glyphs';

/**
 * Разделы поверхности настроек проекта (D9).
 *
 * Раздел открывается по deep-link параметром `section`; неизвестный раздел
 * открывает тулзы — первый раздел без права на чтение.
 */

export type SettingsSection = 'tools' | 'repository' | 'mcp' | 'roles' | 'models';

export const SETTINGS_SECTIONS: readonly SettingsSection[] = [
  'tools',
  'repository',
  'mcp',
  'roles',
  'models',
] as const;

export const SETTINGS_SECTION_LABELS: Record<SettingsSection, string> = {
  tools: 'Тулзы',
  repository: 'Репозиторий',
  mcp: 'MCP-серверы',
  roles: 'Роли',
  models: 'Модели',
};

/** Битмап-глиф каждого раздела во вкладках настроек. */
export const SETTINGS_SECTION_GLYPHS: Record<SettingsSection, GlyphName> = {
  tools: 'tool',
  repository: 'branch',
  mcp: 'terminal',
  roles: 'agent',
  models: 'provider',
};

/** Право на чтение раздела: те же действия, что в policy-слое backend (D14). */
export const SETTINGS_SECTION_PERMISSIONS: Record<SettingsSection, string> = {
  tools: 'tool.read',
  repository: 'repository.read',
  mcp: 'mcp.read',
  roles: 'role.read',
  models: 'provider.read',
};

/** Известен ли раздел настроек. */
export function isSettingsSection(value: string): value is SettingsSection {
  return (SETTINGS_SECTIONS as readonly string[]).includes(value);
}
