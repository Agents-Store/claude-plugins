FROM debian:trixie-slim
RUN apt-get update && apt-get install -y python3
COPY app.py ./
CMD ["python3", "app.py"]
