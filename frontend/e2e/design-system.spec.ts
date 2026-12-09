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
  findBlurViolations,
  findColorViolations,
  findSizeViolations,
  parseHexColor,
  runDesignChecks,
} from './design-system-check.mjs';
import type { Rgb, Violation } from './design-system-check.mjs';

/**
 * Сценарии дизайн-языка berry (Dither / Bitmap): палитра бумаги и чернил,
 * один сигнальный акцент, дизер-примитивы, битмап-глифы статусов, шрифты без CDN,
 * токены как единственный источник, оверлеи, граница ошибок и доступность WCAG AA.
 */

const PREVIEW_PATH = '/src/design/preview/index.html';

const TOKENS_TEXT = readFileSync(path.join(FRONTEND_DIR, TOKENS_REL), 'utf8');
const PATTERNS_TEXT = readFileSync(path.join(FRONTEND_DIR, PATTERNS_REL), 'utf8');

interface StyleSnapshot {
  outlineStyle: string;
  outlineWidth: string;
}

interface TextSample {
  description: string;
  color: number[];
  background: number[];
}

interface StatusSample {
  text: string;
  glyph: string;
  path: string;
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
  return Array.from(document.querySelectorAll('.bd-status, .bd-status-glyph')).map((element) => {
    const svg = element.querySelector('svg[data-glyph]');
    const pathEl = svg ? svg.querySelector('path') : null;
    return {
      text: (element.textContent || '').trim(),
      glyph: svg ? (svg.getAttribute('data-glyph') || '') : '',
      path: pathEl ? (pathEl.getAttribute('d') || '') : '',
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
    return { r: 244, g: 242, b: 236 };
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

test.describe('Дизайн-язык Dither/Bitmap: исходники', () => {
  test('в компонентах, каркасе и поверхностях нет прямых цветов, размеров, градиентов и размытия', async () => {
    const report = runDesignChecks();

    expect(describe(report.errors), describe(report.errors)).toBe('');
  });

  test('проверка ловит подставленный цвет, размер и размытую тень', async () => {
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

    const withBlur = findBlurViolations(
      'src/design/components/Card.css',
      '.bd-card {\n  box-shadow: 0 4px 12px var(--color-shadow);\n  backdrop-filter: blur(8px);\n}',
    );
    expect(withBlur.length).toBe(2);

    const onTokens =
      '.bd-card {\n  color: var(--color-text);\n  padding: var(--space-4);\n  box-shadow: var(--shadow-sm);\n}';
    expect(findColorViolations(file, onTokens)).toEqual([]);
    expect(findSizeViolations(file, onTokens)).toEqual([]);
    expect(findBlurViolations('src/design/components/Card.css', onTokens)).toEqual([]);
  });

  test('палитра: бумага/чернила, один акцент, угольная тёмная тема, контраст AA', async () => {
    const palette = checkPalette(TOKENS_TEXT);

    expect(describe(palette.errors), describe(palette.errors)).toBe('');
    expect(palette.themes.light.get('border-width')).toBe('1px');

    const darkBg = parseHexColor(palette.themes.dark.get('color-bg') ?? '');
    expect(darkBg).not.toBeNull();
    expect(darkBg && darkBg.r === 0 && darkBg.g === 0 && darkBg.b === 0).toBe(false);

    // Оба набора цветовых токенов совпадают.
    const lightColors = [...palette.themes.light.keys()].filter((name) =>
      name.startsWith('color-'),
    );
    const darkColors = [...palette.themes.dark.keys()].filter((name) => name.startsWith('color-'));
    expect(darkColors.sort()).toEqual(lightColors.sort());
  });

  test('в дизайн-системе нет растровых изображений', async () => {
    expect(collectRasterFiles(DESIGN_DIR)).toEqual([]);
    expect(PATTERNS_TEXT).not.toContain('url(');
  });
});

test.describe('Дизайн-язык Dither/Bitmap: отрисованная страница', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(PREVIEW_PATH);
    await expect(page.getByTestId('design-system-preview')).toBeVisible();
  });

  test('шрифты загружаются с того же origin, без сторонних CDN', async ({ page }) => {
    const externalRequests: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.protocol.startsWith('http') && url.origin !== new URL(page.url()).origin) {
        externalRequests.push(request.url());
      }
    });

    await page.reload();
    await expect(page.getByTestId('pixel-font-specimen')).toContainText('BERRY · ДОСКА 0123');
    expect(externalRequests).toEqual([]);
  });

  test('дизер и растровые примитивы применены: пустое состояние, линейка, скелетон, дизерная тень', async ({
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

    const ditherMask = await page.evaluate<string>(
      "(() => { const element = document.querySelector('.bd-dither-shadow');" +
        " if (!element) return 'none';" +
        " const st = getComputedStyle(element, '::after');" +
        " return st.maskImage || st.webkitMaskImage || 'none'; })()",
    );
    expect(ditherMask).not.toBe('none');

    await expect(page.getByTestId('preview-skeleton')).toBeVisible();
  });

  test('смысл статусов передаётся формой битмап-глифов и текстом, а не только цветом', async ({
    page,
  }) => {
    const labels = await page.evaluate<StatusSample[]>(STATUS_SAMPLES);

    expect(labels.length).toBeGreaterThan(0);
    for (const label of labels) {
      expect(label.text.length).toBeGreaterThan(0);
      expect(label.glyph.length).toBeGreaterThan(0);
      expect(label.path.length).toBeGreaterThan(0);
    }

    const distinctShapes = new Set(labels.map((label) => label.path));
    expect(distinctShapes.size).toBeGreaterThanOrEqual(5);
  });

  test('фокус виден и порядок обхода с клавиатуры совпадает с порядком чтения', async ({
    page,
  }) => {
    await page.keyboard.press('Tab');
    const focus = await page.evaluate<StyleSnapshot | null>(FOCUS_SNAPSHOT);
    expect(focus).not.toBeNull();
    expect(focus?.outlineStyle).not.toBe('none');
    expect(Number.parseFloat(focus?.outlineWidth ?? '0')).toBeGreaterThan(0);

    // Сбрасываем фокус и проверяем последовательный обход первых элементов.
    await page.reload();
    await expect(page.getByTestId('design-system-preview')).toBeVisible();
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

  test('диалог закрывается по Escape и возвращает фокус на кнопку', async ({ page }) => {
    const openButton = page.getByTestId('preview-dialog-open');
    await openButton.click();
    await expect(page.getByTestId('preview-dialog')).toBeVisible();

    await page.keyboard.press('Escape');
    await expect(page.getByTestId('preview-dialog')).toHaveCount(0);
    await expect(openButton).toBeFocused();
  });

  test('тост появляется по действию и изолированная ошибка панели восстанавливается', async ({
    page,
  }) => {
    await page.getByTestId('preview-toast-trigger').click();
    await expect(page.getByTestId('toast')).toContainText('Настройки сохранены');

    await page.getByTestId('preview-crash-trigger').click();
    await expect(page.getByTestId('panel-error')).toBeVisible();
    await page.getByTestId('panel-error').getByRole('button', { name: 'Повторить' }).click();
    await expect(page.getByTestId('panel-error')).toHaveCount(0);
  });

  test('prefers-reduced-motion отключает переходы и анимацию скелетона', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });

    const duration = await page.evaluate<string>(
      "(() => { const button = document.querySelector('.bd-button');" +
        " return button ? getComputedStyle(button).transitionDuration : '0s'; })()",
    );
    expect(Number.parseFloat(duration)).toBeLessThan(0.05);

    const skeletonAnim = await page.evaluate<string>(
      "(() => { const sk = document.querySelector('.bd-skeleton');" +
        " return sk ? getComputedStyle(sk, '::before').animationName : 'none'; })()",
    );
    expect(skeletonAnim).toBe('none');
  });

  test('контраст текста на странице не ниже 4.5:1 в светлой и тёмной темах', async ({ page }) => {
    for (const colorScheme of ['light', 'dark'] as const) {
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
