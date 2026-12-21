FROM python:3.12-alpine

RUN apk add --no-cache docker-cli
COPY --from=restic/restic:0.20.0 /usr/bin/restic /usr/local/bin/restic

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY surek /app/surek
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "-m", "surek.backup.runner"]
CMD ["serve"]
