import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { ThemeProvider } from '../../app/theme/ThemeProvider';
import { LiquidGlassProvider, ToastProvider } from '../components';
import { DesignSystemPreview } from './DesignSystemPreview';
import '../fonts.css';
import '../tokens.css';
import '../global.css';
import '../components.css';
import './preview.css';

const container = document.getElementById('root');
if (!container) {
  throw new Error('Не найден корневой элемент #root');
}

createRoot(container).render(
  <StrictMode>
    <ThemeProvider>
      <LiquidGlassProvider>
        <ToastProvider>
          <DesignSystemPreview />
        </ToastProvider>
      </LiquidGlassProvider>
    </ThemeProvider>
  </StrictMode>,
);
