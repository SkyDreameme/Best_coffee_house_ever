# Best-_coffee_house_ever

## Трекер задач
Доска «Первый глоток» (GitHub Projects): https://github.com/users/kovsharovick/projects/1/views/1

## Запуск

Для локального запуска скопируйте `.env.example` в `.env` и задайте свои значения
`SECRET_KEY`, `MANAGER_PASSWORD` и `BARISTA_PASSWORD`. Запустите из корня проекта:

```bash
python -m pip install -r requirements.txt
python -m scripts.seed
python -m uvicorn web.api:app
```

Откройте [Swagger UI](http://127.0.0.1:8000/docs).
