FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# The container runs as a normal user. Files written during a run are lost when the run ends.
RUN useradd --create-home app && mkdir -p /app/data /app/reports /app/logs && chown -R app /app && chmod u+w /app /app/data /app/reports /app/logs
USER app

ENTRYPOINT ["python", "manage.py"]
CMD ["check_config"]
