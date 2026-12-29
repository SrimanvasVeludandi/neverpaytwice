FROM python:3.12-slim
RUN useradd --uid 10001 app && mkdir /data && chown app /data
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY neverpaytwice neverpaytwice
RUN pip install --no-cache-dir .
COPY examples examples
USER 10001
EXPOSE 8080
CMD ["neverpaytwice", "run", "examples/gate.yaml", "--http", "0.0.0.0:8080"]
