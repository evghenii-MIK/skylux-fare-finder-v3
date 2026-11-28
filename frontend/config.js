// Адрес бэкенда. Перед деплоем на Netlify впишите URL сервиса на Render.
// Ключ API сюда НЕ кладём: статический JS виден всем. Пользователь вводит его в «Настройках».
window.SKYLUX_CONFIG = {
  apiBase: (location.hostname === "localhost" || location.hostname === "127.0.0.1")
    ? "http://127.0.0.1:8080"
    : "https://YOUR-BACKEND.onrender.com",
  pollIntervalMs: 2000,
};
