// PM2-конфиг FunPayVertex: два процесса (бот + демпер) на интерпретаторе из venv.
// Запуск: pm2 start ecosystem.config.js && pm2 save
// Пути под VPS (/root/bots/FunPayVertex) — поправить, если папка другая.
module.exports = {
  apps: [
    {
      name: "vertex",
      script: "main.py",
      cwd: "/root/bots/FunPayVertex",
      interpreter: "/root/bots/FunPayVertex/venv/bin/python",
      autorestart: true,
      restart_delay: 5000,
      env: {
        TZ: "Europe/Moscow",        // FunPay живёт по Москве — даты заказов/логи в одном поясе
        PYTHONUNBUFFERED: "1",      // логи в pm2 logs идут сразу, без буферизации
      },
    },
    {
      name: "vertex-dumper",
      script: "dumper.py",
      cwd: "/root/bots/FunPayVertex",
      interpreter: "/root/bots/FunPayVertex/venv/bin/python",
      autorestart: true,
      restart_delay: 5000,
      env: {
        TZ: "Europe/Moscow",
        PYTHONUNBUFFERED: "1",
      },
    },
  ],
};
