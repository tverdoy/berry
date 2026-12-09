// Инициализация темы до первой отрисовки без inline-скрипта (совместимо с CSP script-src 'self').
try {
  var mode = localStorage.getItem('berry.theme');
  if (mode === 'light' || mode === 'dark') {
    document.documentElement.setAttribute('data-theme', mode);
  }
} catch (error) {
  /* хранилище недоступно — используется системная тема */
}
