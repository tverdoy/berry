import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { DesignSystemPreview } from './DesignSystemPreview';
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
    <DesignSystemPreview />
  </StrictMode>,
);
