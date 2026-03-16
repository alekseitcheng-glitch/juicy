   FROM python:3.12-slim
   WORKDIR /app
   COPY requirements.txt .
   RUN pip install --no-cache-dir -r requirements.txt
   COPY . .
   CMD ["python", "bot.py"]
```
4. **`.gitignore`** — to keep secrets out of GitHub:
```
   .env
   __pycache__/
   *.pyc
