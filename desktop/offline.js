'use strict';

const status = document.getElementById('status');
const retry = document.getElementById('retry');
const start = document.getElementById('start');

retry.addEventListener('click', async () => {
  retry.disabled = true;
  status.textContent = 'Проверка подключения…';
  try {
    const ready = await window.gorgonaDesktop.retry();
    if (!ready) status.textContent = 'Служба пока недоступна.';
  } catch {
    status.textContent = 'Ошибка подключения. Повторите попытку.';
  } finally {
    retry.disabled = false;
  }
});

start.addEventListener('click', async () => {
  start.disabled = true;
  status.textContent = 'Запуск мониторинга…';
  try {
    const launched = await window.gorgonaDesktop.startService();
    status.textContent = launched ? 'Запуск запрошен. Повторите подключение через несколько секунд.'
      : 'Не удалось запустить установленную службу.';
  } catch {
    status.textContent = 'Ошибка запуска. Повторите попытку.';
  } finally {
    start.disabled = false;
  }
});
