import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { App } from './app/App';
import './design/fonts.css';
import './design/tokens.css';
import './design/global.css';
import './design/components.css';
import './app/layout/app-layout.css';
import './features/auth/auth.css';
import './features/workspace.css';
import './assistant/assistant.css';
import './surfaces/model-providers/model-providers.css';
import './surfaces/project-tools/project-tools.css';

const container = document.getElementById('root');
if (!container) {
  throw new Error('Не найден корневой элемент #root');
}

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
