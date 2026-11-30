# Best-_coffee_house_ever

## Трекер задач
Доска «Первый глоток» (GitHub Projects): https://github.com/users/kovsharovick/projects/1/views/1

### Первый запуск

В Windows PowerShell создайте среду командой `py -3.12 -m venv .venv`, активируйте её через `.\.venv\Scripts\Activate.ps1` и при первом запуске скопируйте конфигурацию командой `Copy-Item .env.example .env`. Команды с python выше работают после активации. Для запуска в Docker с заполненным .env используйте `docker compose up --build`. Данные сохраняются в именованном томе.

Контракт для будущих клиентов бота и панели доступен на http://127.0.0.1:8000/docs при работающем API.
