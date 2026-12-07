import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';

import { expect, test } from '@playwright/test';

import {
  DESIGN_DIR,
  FRONTEND_DIR,
  PATTERNS_REL,
  TOKENS_REL,
  checkPalette,
  contrastRatio,
  findColorViolations,
  findSizeViolations,
  parseHexColor,
  runDesignChecks,
} from './design-system-check.mjs';
import type { Rgb, Violation } from './design-system-check.mjs';

/**
 * Сценарии дизайн-системы berry: палитра 1-bit, растровые примитивы,
 * токены как единственный источник цветов и размеров, доступность.
 *
 * Браузерная часть выполняется строкой-выражением: проект e2e собран без
 * библиотеки DOM, поэтому обращения к document и getComputedStyle идут
 * из кода страницы, а не из TypeScript.
 */

/** Страница-превью дизайн-системы: рендерит настоящие компоненты. */
const PREVIEW_PATH = '/src/design/preview/index.html';

const TOKENS_TEXT = readFileSync(path.join(FRONTEND_DIR, TOKENS_REL), 'utf8');
const PATTERNS_TEXT = readFileSync(path.join(FRONTEND_DIR, PATTERNS_REL), 'utf8');

interface StyleSnapshot {
  outlineStyle: string;
  outlineWidth: string;
  backgroundImage: string;
  backgroundColor: string;
  color: string;
  transitionDuration: string;
  display: string;
  visibility: string;
}

interface TextSample {
  description: string;
  color: number[];
  background: number[];
}

interface StatusSample {
  text: string;
  mark: boolean;
  pattern: string;
  color: string;
}

const FOCUS_SNAPSHOT = `(() => {
  const element = document.activeElement;
  if (!element) {
    return null;
  }
  const style = getComputedStyle(element);
  return {
    outlineStyle: style.outlineStyle,
    outlineWidth: style.outlineWidth,
    backgroundImage: style.backgroundImage,
    backgroundColor: style.backgroundColor,
    color: style.color,
    transitionDuration: style.transitionDuration,
    display: style.display,
    visibility: style.visibility,
  };
})()`;

const FOCUSABLE_ORDER = `(() => {
  const selector =
    'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
    'textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(document.querySelectorAll(selector))
    .filter((element) => {
      const style = getComputedStyle(element);
      if (style.display === 'none' || style.visibility === 'hidden') {
        return false;
      }
      // В обход попадают только элементы с положительным tabIndex:
      // у вкладок вне выбранной стоит tabindex="-1".
      return element.tabIndex >= 0;
    })
    .map((element) => {
      const label = element.getAttribute('aria-label') || (element.textContent || '').trim();
      return element.tagName.toLowerCase() + ':' + label;
    });
})()`;

const ACTIVE_ELEMENT = `(() => {
  const element = document.activeElement;
  if (!element) {
    return '';
  }
  const label = element.getAttribute('aria-label') || (element.textContent || '').trim();
  return element.tagName.toLowerCase() + ':' + label;
})()`;

const STATUS_SAMPLES = `(() => {
  return Array.from(document.querySelectorAll('.bd-status')).map((element) => {
    const mark = element.querySelector('.bd-status__mark');
    return {
      text: (element.textContent || '').trim(),
      mark: Boolean(mark),
      pattern: mark ? getComputedStyle(mark).backgroundImage : 'none',
      color: getComputedStyle(element).color,
    };
  });
})()`;

const TEXT_SAMPLES = `(() => {
  const parseColor = (value) => {
    const match = value.match(/rgba?\\(\\s*(\\d+)[,\\s]+(\\d+)[,\\s]+(\\d+)(?:[,/\\s]+([\\d.]+))?\\s*\\)/);
    if (!match) {
      return null;
    }
    return {
      r: Number(match[1]),
      g: Number(match[2]),
      b: Number(match[3]),
      a: match[4] === undefined ? 1 : Number(match[4]),
    };
  };
  const backgroundOf = (element) => {
    let node = element;
    while (node) {
      const color = parseColor(getComputedStyle(node).backgroundColor);
      if (color && color.a > 0) {
        return { r: color.r, g: color.g, b: color.b };
      }
      node = node.parentElement;
    }
    return { r: 255, g: 255, b: 255 };
  };
  const result = [];
  for (const element of Array.from(document.querySelectorAll('body *'))) {
    const text = Array.from(element.childNodes)
      .filter((node) => node.nodeType === 3)
      .map((node) => node.textContent || '')
      .join(' ')
      .trim();
    if (!text) {
      continue;
    }
    if (element.classList.contains('bd-visually-hidden')) {
      continue;
    }
    const style = getComputedStyle(element);
    if (style.display === 'none' || style.visibility === 'hidden') {
      continue;
    }
    const color = parseColor(style.color);
    if (!color) {
      continue;
    }
    const background = backgroundOf(element);
    result.push({
      description:
        element.tagName.toLowerCase() +
        '.' +
        String(element.className) +
        ' «' +
        text.slice(0, 24) +
        '»',
      color: [color.r, color.g, color.b],
      background: [background.r, background.g, background.b],
    });
  }
  return result;
})()`;

function describe(violations: Violation[]): string {
  return violations.map((item) => item.file + ':' + item.line + ' — ' + item.message).join('\n');
}

function collectRasterFiles(dir: string): string[] {
  const found: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...collectRasterFiles(full));
      continue;
    }
    if (/\.(png|jpe?g|gif|webp|avif|bmp|ico)$/i.test(entry.name)) {
      found.push(path.relative(FRONTEND_DIR, full));
    }
  }
  return found;
}

test.describe('Дизайн-система 1-bit: исходники', () => {
  test('в компонентах и поверхностях нет прямых цветов и размеров', async () => {
    const report = runDesignChecks();

    expect(describe(report.errors), describe(report.errors)).toBe('');
  });

  test('проверка ловит подставленный цвет и размер', async () => {
    const file = 'src/design/components/Card.tsx';

    const withColor = findColorViolations(file, '.bd-card {\n  color: #ff0000;\n}');
    expect(withColor.length).toBeGreaterThan(0);
    expect(withColor[0]?.kind).toBe('color');

    const withNamedColor = findColorViolations(
      'src/design/components/Card.css',
      '.bd-card {\n  background: tomato;\n}',
    );
    expect(withNamedColor.length).toBeGreaterThan(0);

    const withInlineColor = findColorViolations(file, "<div style={{ color: 'tomato' }} />");
    expect(withInlineColor.length).toBeGreaterThan(0);

    const withSize = findSizeViolations(
      'src/design/components/Card.css',
      '.bd-card {\n  padding: 12px;\n}',
    );
    expect(withSize.length).toBeGreaterThan(0);
    expect(withSize[0]?.kind).toBe('size');

    const onTokens = '.bd-card {\n  color: var(--color-text);\n  padding: var(--space-4);\n}';
    expect(findColorViolations(file, onTokens)).toEqual([]);
    expect(findSizeViolations(file, onTokens)).toEqual([]);
  });

  test('палитра: монохромная база, один акцент, границы 1px, плоские тени', async () => {
    const palette = checkPalette(TOKENS_TEXT);

    expect(describe(palette.errors), describe(palette.errors)).toBe('');

    const light = palette.themes.light;
    const accentFamily = ['color-accent', 'color-accent-hover', 'color-accent-soft', 'color-focus'];

    for (const [name, value] of light) {
      if (!name.startsWith('color-') || accentFamily.includes(name)) {
        continue;
      }
      const color = parseHexColor(value);
      expect(color, name + ' должен быть hex-цветом').not.toBeNull();
      if (!color) {
        continue;
      }
      expect(
        color.r === color.g && color.g === color.b,
        name + ' должен быть серым: монохромная база',
      ).toBe(true);
    }

    // Ширина границы от темы не зависит: токен задаётся один раз.
    expect(light.get('border-width')).toBe('1px');
    expect(light.get('border-width-accent')).toBe('1px');
  });

  test('тёмная тема — инверсия той же палитры', async () => {
    const palette = checkPalette(TOKENS_TEXT);
    const lightColors = [...palette.themes.light.keys()].filter((name) =>
      name.startsWith('color-'),
    );
    const darkColors = [...palette.themes.dark.keys()].filter((name) => name.startsWith('color-'));

    expect(darkColors.sort()).toEqual(lightColors.sort());
    expect(palette.errors.filter((item) => item.kind === 'palette')).toEqual([]);
  });

  test('контраст текста не ниже 4.5:1 в светлой и тёмной темах', async () => {
    const palette = checkPalette(TOKENS_TEXT);
    const pairs: Array<[string, string]> = [
      ['color-text', 'color-bg'],
      ['color-text', 'color-surface'],
      ['color-text-muted', 'color-surface'],
      ['color-text-subtle', 'color-surface'],
      ['color-accent', 'color-surface'],
      ['color-on-accent', 'color-accent'],
    ];

    for (const [themeName, tokens] of Object.entries(palette.themes)) {
      for (const [foreground, background] of pairs) {
        const front = parseHexColor(tokens.get(foreground) ?? '');
        const back = parseHexColor(tokens.get(background) ?? '');
        expect(front, themeName + ': ' + foreground).not.toBeNull();
        expect(back, themeName + ': ' + background).not.toBeNull();
        if (!front || !back) {
          continue;
        }
        expect(
          contrastRatio(front, back),
          themeName + ': ' + foreground + ' на ' + background,
        ).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  test('в дизайн-системе нет растровых изображений', async () => {
    expect(collectRasterFiles(DESIGN_DIR)).toEqual([]);
    expect(PATTERNS_TEXT).not.toContain('url(');
    expect(TOKENS_TEXT).not.toContain('url(');
  });
});

test.describe('Дизайн-система 1-bit: отрисованная страница', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(PREVIEW_PATH);
    await expect(page.getByTestId('design-system-preview')).toBeVisible();
  });

  test('растровые примитивы применены: пустое состояние, метки статуса, заголовок раздела', async ({
    page,
  }) => {
    const emptyBackground = await page.evaluate<string>(
      "(() => { const element = document.querySelector('.bd-empty');" +
        " return element ? getComputedStyle(element).backgroundImage : 'none'; })()",
    );
    expect(emptyBackground).not.toBe('none');

    const ruleBackground = await page.evaluate<string>(
      "(() => { const element = document.querySelector('.bd-section__rule');" +
        " return element ? getComputedStyle(element).backgroundImage : 'none'; })()",
    );
    expect(ruleBackground).not.toBe('none');

    const marks = await page.evaluate<string[]>(
      "Array.from(document.querySelectorAll('.bd-status__mark'))" +
        '.map((element) => getComputedStyle(element).backgroundImage)',
    );
    expect(marks.filter((mark) => mark !== 'none').length).toBeGreaterThan(0);

    // Фон графа: примитив сетки объявлен в стилях и доступен поверхностям.
    expect(PATTERNS_TEXT).toContain('.bd-pattern--grid');
    expect(PATTERNS_TEXT).toContain('.bd-pattern--dots');
    expect(PATTERNS_TEXT).toContain('.bd-pattern--pixels');
  });

  test('фокус виден при обходе с клавиатуры', async ({ page }) => {
    await page.keyboard.press('Tab');

    const focus = await page.evaluate<StyleSnapshot | null>(FOCUS_SNAPSHOT);

    expect(focus).not.toBeNull();
    expect(focus?.outlineStyle).not.toBe('none');
    expect(Number.parseFloat(focus?.outlineWidth ?? '0')).toBeGreaterThan(0);
  });

  test('порядок обхода с клавиатуры совпадает с порядком чтения', async ({ page }) => {
    const expected = await page.evaluate<string[]>(FOCUSABLE_ORDER);

    expect(expected.length).toBeGreaterThan(0);

    const visited: string[] = [];
    for (let index = 0; index < expected.length; index += 1) {
      await page.keyboard.press('Tab');
      visited.push(await page.evaluate<string>(ACTIVE_ELEMENT));
    }

    expect(visited).toEqual(expected);
  });

  test('вкладки управляются стрелками с клавиатуры', async ({ page }) => {
    const plan = page.getByRole('tab', { name: 'План' });
    await plan.focus();

    await page.keyboard.press('ArrowRight');

    await expect(page.getByRole('tab', { name: 'Артефакты' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await expect(page.getByRole('tabpanel')).toContainText('Список артефактов');
  });

  test('смысл состояния передаётся текстом и узором, а не только цветом', async ({ page }) => {
    const labels = await page.evaluate<StatusSample[]>(STATUS_SAMPLES);

    expect(labels.length).toBeGreaterThan(0);
    for (const label of labels) {
      expect(label.text.length).toBeGreaterThan(0);
      expect(label.mark).toBe(true);
    }

    const shapes = new Set(labels.map((label) => label.pattern + '|' + label.color));
    expect(shapes.size).toBeGreaterThan(1);
  });

  test('prefers-reduced-motion отключает переходы', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });

    const duration = await page.evaluate<string>(
      "(() => { const button = document.querySelector('.bd-button');" +
        " return button ? getComputedStyle(button).transitionDuration : '0s'; })()",
    );

    expect(Number.parseFloat(duration)).toBeLessThan(0.05);
  });

  test('контраст текста на странице не ниже 4.5:1 в светлой и тёмной темах', async ({ page }) => {
    for (const colorScheme of ['light', 'dark'] as const) {
      // Переходы выключены: смена темы меняет цвета мгновенно, иначе
      // замер попадает в середину анимации цвета.
      await page.emulateMedia({ colorScheme, reducedMotion: 'reduce' });

      const samples = await page.evaluate<TextSample[]>(TEXT_SAMPLES);

      expect(samples.length).toBeGreaterThan(0);

      const lowContrast = samples
        .map((sample) => ({
          description: sample.description,
          ratio: contrastRatio(
            { r: sample.color[0], g: sample.color[1], b: sample.color[2] } as Rgb,
            { r: sample.background[0], g: sample.background[1], b: sample.background[2] } as Rgb,
          ),
        }))
        .filter((sample) => sample.ratio < 4.5);

      expect(
        lowContrast.map((sample) => sample.description + ' — ' + sample.ratio.toFixed(2)),
        colorScheme + ': текст ниже 4.5:1',
      ).toEqual([]);
    }
  });
});
