# Fake Vast.ai API for local integration tests. Never ship to a real cluster.
FROM python:3.14-slim
RUN useradd --uid 10001 --create-home fakevast
COPY server.py /app/server.py
USER 10001
EXPOSE 8080
ENTRYPOINT ["python", "/app/server.py"]
